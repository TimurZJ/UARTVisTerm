/*
 * fast_serial.c — Native low-latency serial engine for the Serial Plotter.
 *
 * Implements a small, self-contained C library exposing:
 *
 *   fs_handle* fs_open(const char* port, int baudrate, int idle_gap_ms,
 *                      char* errbuf, int errlen);
 *   void       fs_close(fs_handle* h);
 *   int        fs_write(fs_handle* h, const void* data, int len);
 *   int        fs_read_packet(fs_handle* h, void* buf, int buflen,
 *                             int timeout_ms);
 *   void       fs_set_idle_gap_ms(fs_handle* h, int ms);
 *
 * Design (see the project master plan):
 *   - Two lock-free SPSC ring buffers (1 MB, power of two) using C11
 *     <stdatomic.h> with acquire/release ordering: RX (C -> Python) and
 *     TX (Python -> C).
 *   - Dedicated native OS RX/TX threads.
 *   - MCU-style IDLE packet detection: bytes are accumulated in the RX
 *     thread and flushed as a length-prefixed packet [uint16 len][payload]
 *     once the configured idle gap expires (or MAX_PACKET is reached).
 *   - Live idle-gap reconfiguration through an atomic.
 *
 * Build with the accompanying Makefile; the output lands in build/ and is
 * loaded via ctypes from python_c_serial.py.
 */

/* Enable POSIX extensions (clock_gettime, cfmakeraw) on Linux. */
#ifndef _WIN32
  #ifndef _GNU_SOURCE
    #define _GNU_SOURCE
  #endif
  #ifndef _DEFAULT_SOURCE
    #define _DEFAULT_SOURCE
  #endif
#endif

#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <stdatomic.h>

#define FS_RING_CAP   (1u << 20)   /* 1 MiB per ring, must be power of two */
#define FS_MAX_PACKET 65535u       /* uint16 length prefix limit            */

#ifdef _WIN32
  #define WIN32_LEAN_AND_MEAN
  #include <windows.h>
  #include <process.h>
  #define FS_EXPORT __declspec(dllexport)
  typedef HANDLE fs_thread_t;
#else
  #include <pthread.h>
  #include <fcntl.h>
  #include <unistd.h>
  #include <termios.h>
  #include <poll.h>
  #include <errno.h>
  #include <time.h>
  #define FS_EXPORT __attribute__((visibility("default")))
  typedef pthread_t fs_thread_t;
#endif

/* ------------------------------------------------------------------ */
/* Lock-free SPSC ring buffer                                          */
/* ------------------------------------------------------------------ */
typedef struct {
    uint8_t      *buf;
    size_t        cap;
    atomic_size_t head;   /* written by producer (release) */
    atomic_size_t tail;   /* written by consumer (release) */
} fs_ring;

static void rb_init(fs_ring *r, size_t cap)
{
    r->cap = cap;
    r->buf = (uint8_t *)malloc(cap);
    atomic_store_explicit(&r->head, 0, memory_order_relaxed);
    atomic_store_explicit(&r->tail, 0, memory_order_relaxed);
}

static void rb_destroy(fs_ring *r)
{
    free(r->buf);
    r->buf = NULL;
}

static size_t rb_used(fs_ring *r)
{
    size_t head = atomic_load_explicit(&r->head, memory_order_acquire);
    size_t tail = atomic_load_explicit(&r->tail, memory_order_acquire);
    return head - tail;
}

static size_t rb_free(fs_ring *r)
{
    return r->cap - rb_used(r);
}

/* Producer side: caller must ensure free space >= n. */
static void rb_write(fs_ring *r, const uint8_t *src, size_t n)
{
    size_t head = atomic_load_explicit(&r->head, memory_order_relaxed);
    size_t pos  = head & (r->cap - 1);
    size_t first = r->cap - pos;
    if (first > n)
        first = n;
    memcpy(r->buf + pos, src, first);
    if (n > first)
        memcpy(r->buf, src + first, n - first);
    atomic_store_explicit(&r->head, head + n, memory_order_release);
}

/* Consumer side: advance the read pointer by n bytes. */
static void rb_read(fs_ring *r, uint8_t *dst, size_t n)
{
    size_t tail = atomic_load_explicit(&r->tail, memory_order_relaxed);
    size_t pos  = tail & (r->cap - 1);
    size_t first = r->cap - pos;
    if (first > n)
        first = n;
    memcpy(dst, r->buf + pos, first);
    if (n > first)
        memcpy(dst + first, r->buf, n - first);
    atomic_store_explicit(&r->tail, tail + n, memory_order_release);
}

/* Consumer side: copy without consuming. */
static void rb_peek(fs_ring *r, size_t offset, uint8_t *dst, size_t n)
{
    size_t tail = atomic_load_explicit(&r->tail, memory_order_acquire);
    size_t start = (tail + offset) & (r->cap - 1);
    size_t first = r->cap - start;
    if (first > n)
        first = n;
    memcpy(dst, r->buf + start, first);
    if (n > first)
        memcpy(dst + first, r->buf, n - first);
}

/* ------------------------------------------------------------------ */
/* Platform helpers                                                    */
/* ------------------------------------------------------------------ */
struct fs_handle {
#ifdef _WIN32
    HANDLE h;
#else
    int fd;
#endif
    fs_ring rx;
    fs_ring tx;
    atomic_int           stop;
    atomic_uint_fast64_t idle_gap_ns;

    fs_thread_t rx_thread;
    fs_thread_t tx_thread;
    int rx_started;
    int tx_started;

#ifdef _WIN32
    CRITICAL_SECTION   rx_mtx;
    CONDITION_VARIABLE rx_cv;
    CRITICAL_SECTION   tx_mtx;
    CONDITION_VARIABLE tx_cv;
#else
    pthread_mutex_t rx_mtx;
    pthread_cond_t  rx_cv;
    pthread_mutex_t tx_mtx;
    pthread_cond_t  tx_cv;
#endif
};

static uint64_t mono_ns(void)
{
#ifdef _WIN32
    static LARGE_INTEGER freq;
    static int init = 0;
    LARGE_INTEGER c;
    if (!init) {
        QueryPerformanceFrequency(&freq);
        init = 1;
    }
    QueryPerformanceCounter(&c);
    return (uint64_t)((double)c.QuadPart * 1000000000.0 / (double)freq.QuadPart);
#else
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
#endif
}

static uint64_t now_ms(void)
{
#ifdef _WIN32
    return (uint64_t)GetTickCount64();
#else
    return mono_ns() / 1000000ULL;
#endif
}

/* ------------------------------------------------------------------ */
/* Synchronisation primitives                                          */
/* ------------------------------------------------------------------ */
static int sync_init(struct fs_handle *h)
{
#ifdef _WIN32
    InitializeCriticalSection(&h->rx_mtx);
    InitializeConditionVariable(&h->rx_cv);
    InitializeCriticalSection(&h->tx_mtx);
    InitializeConditionVariable(&h->tx_cv);
    return 0;
#else
    if (pthread_mutex_init(&h->rx_mtx, NULL) != 0)
        return -1;
    if (pthread_cond_init(&h->rx_cv, NULL) != 0)
        return -1;
    if (pthread_mutex_init(&h->tx_mtx, NULL) != 0)
        return -1;
    if (pthread_cond_init(&h->tx_cv, NULL) != 0)
        return -1;
    return 0;
#endif
}

static void sync_destroy(struct fs_handle *h)
{
#ifdef _WIN32
    DeleteCriticalSection(&h->rx_mtx);
    DeleteCriticalSection(&h->tx_mtx);
#else
    pthread_mutex_destroy(&h->rx_mtx);
    pthread_cond_destroy(&h->rx_cv);
    pthread_mutex_destroy(&h->tx_mtx);
    pthread_cond_destroy(&h->tx_cv);
#endif
}

static void signal_rx(struct fs_handle *h)
{
#ifdef _WIN32
    EnterCriticalSection(&h->rx_mtx);
    WakeConditionVariable(&h->rx_cv);
    LeaveCriticalSection(&h->rx_mtx);
#else
    pthread_mutex_lock(&h->rx_mtx);
    pthread_cond_signal(&h->rx_cv);
    pthread_mutex_unlock(&h->rx_mtx);
#endif
}

static void signal_tx(struct fs_handle *h)
{
#ifdef _WIN32
    EnterCriticalSection(&h->tx_mtx);
    WakeConditionVariable(&h->tx_cv);
    LeaveCriticalSection(&h->tx_mtx);
#else
    pthread_mutex_lock(&h->tx_mtx);
    pthread_cond_signal(&h->tx_cv);
    pthread_mutex_unlock(&h->tx_mtx);
#endif
}

static void wait_rx(struct fs_handle *h, int ms)
{
    if (ms < 0)
        ms = 0;
#ifdef _WIN32
    EnterCriticalSection(&h->rx_mtx);
    if (rb_used(&h->rx) < 2)
        SleepConditionVariableCS(&h->rx_cv, &h->rx_mtx, (DWORD)ms);
    LeaveCriticalSection(&h->rx_mtx);
#else
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    ts.tv_sec  += ms / 1000;
    ts.tv_nsec += (long)(ms % 1000) * 1000000L;
    if (ts.tv_nsec >= 1000000000L) {
        ts.tv_sec  += 1;
        ts.tv_nsec -= 1000000000L;
    }
    pthread_mutex_lock(&h->rx_mtx);
    if (rb_used(&h->rx) < 2)
        pthread_cond_timedwait(&h->rx_cv, &h->rx_mtx, &ts);
    pthread_mutex_unlock(&h->rx_mtx);
#endif
}

static void wait_tx(struct fs_handle *h, int ms)
{
    if (ms < 0)
        ms = 0;
#ifdef _WIN32
    EnterCriticalSection(&h->tx_mtx);
    if (rb_used(&h->tx) == 0)
        SleepConditionVariableCS(&h->tx_cv, &h->tx_mtx, (DWORD)ms);
    LeaveCriticalSection(&h->tx_mtx);
#else
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    ts.tv_sec  += ms / 1000;
    ts.tv_nsec += (long)(ms % 1000) * 1000000L;
    if (ts.tv_nsec >= 1000000000L) {
        ts.tv_sec  += 1;
        ts.tv_nsec -= 1000000000L;
    }
    pthread_mutex_lock(&h->tx_mtx);
    if (rb_used(&h->tx) == 0)
        pthread_cond_timedwait(&h->tx_cv, &h->tx_mtx, &ts);
    pthread_mutex_unlock(&h->tx_mtx);
#endif
}

/* ------------------------------------------------------------------ */
/* Packet commit (RX thread -> RX ring)                                */
/* ------------------------------------------------------------------ */
static void commit_packet(struct fs_handle *h, const uint8_t *acc, size_t *acc_len)
{
    size_t len = *acc_len;
    *acc_len = 0;
    if (len == 0)
        return;
    if (len > FS_MAX_PACKET)
        len = FS_MAX_PACKET;
    if (rb_free(&h->rx) < len + 2)
        return; /* drop whole packet on overflow rather than block RX */
    uint8_t hdr[2];
    hdr[0] = (uint8_t)(len & 0xFF);
    hdr[1] = (uint8_t)((len >> 8) & 0xFF);
    rb_write(&h->rx, hdr, 2);
    rb_write(&h->rx, acc, len);
    signal_rx(h);
}

/* ------------------------------------------------------------------ */
/* Native I/O helpers                                                  */
/* ------------------------------------------------------------------ */
#ifdef _WIN32

static int write_all(struct fs_handle *h, const uint8_t *data, size_t len)
{
    size_t off = 0;
    while (off < len) {
        DWORD written = 0;
        if (!WriteFile(h->h, data + off, (DWORD)(len - off), &written, NULL))
            return -1;
        if (written == 0)
            break;
        off += written;
    }
    return (int)off;
}

static unsigned __stdcall tx_thread_fn(void *arg)
{
    struct fs_handle *h = (struct fs_handle *)arg;
    uint8_t tmp[4096];
    while (!atomic_load_explicit(&h->stop, memory_order_acquire)) {
        size_t used = rb_used(&h->tx);
        if (used == 0) {
            wait_tx(h, 100);
            continue;
        }
        size_t n = used > sizeof(tmp) ? sizeof(tmp) : used;
        rb_read(&h->tx, tmp, n);
        write_all(h, tmp, n);
    }
    return 0;
}

static unsigned __stdcall rx_thread_fn(void *arg)
{
    struct fs_handle *h = (struct fs_handle *)arg;
    uint8_t acc[FS_MAX_PACKET];
    size_t acc_len = 0;
    uint64_t last_ns = 0;
    uint8_t tmp[8192];

    while (!atomic_load_explicit(&h->stop, memory_order_acquire)) {
        uint64_t gap_ns = atomic_load_explicit(&h->idle_gap_ns, memory_order_relaxed);

        if (acc_len > 0) {
            uint64_t elapsed = mono_ns() - last_ns;
            if (elapsed >= gap_ns) {
                commit_packet(h, acc, &acc_len);
                continue;
            }
        }

        DWORD nread = 0;
        if (!ReadFile(h->h, tmp, (DWORD)sizeof(tmp), &nread, NULL)) {
            break;
        }
        if (nread == 0) {
            if (acc_len > 0 && mono_ns() - last_ns >= gap_ns)
                commit_packet(h, acc, &acc_len);
            else
                Sleep(1);
            continue;
        }
        uint64_t now = mono_ns();
        size_t off = 0;
        while (off < (size_t)nread) {
            size_t space = FS_MAX_PACKET - acc_len;
            if (space == 0) {
                commit_packet(h, acc, &acc_len);
                space = FS_MAX_PACKET;
            }
            size_t chunk = (size_t)nread - off;
            if (chunk > space)
                chunk = space;
            memcpy(acc + acc_len, tmp + off, chunk);
            acc_len += chunk;
            off += chunk;
        }
        last_ns = now;
    }
    if (acc_len > 0)
        commit_packet(h, acc, &acc_len);
    return 0;
}

#else /* POSIX */

static int write_all(struct fs_handle *h, const uint8_t *data, size_t len)
{
    size_t off = 0;
    while (off < len) {
        ssize_t n = write(h->fd, data + off, len - off);
        if (n > 0) {
            off += (size_t)n;
            continue;
        }
        if (n < 0 && (errno == EINTR))
            continue;
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            struct pollfd pfd;
            pfd.fd = h->fd;
            pfd.events = POLLOUT;
            pfd.revents = 0;
            if (poll(&pfd, 1, 100) < 0 && errno != EINTR)
                return -1;
            continue;
        }
        return -1;
    }
    return (int)off;
}

static void *tx_thread_fn(void *arg)
{
    struct fs_handle *h = (struct fs_handle *)arg;
    uint8_t tmp[4096];
    while (!atomic_load_explicit(&h->stop, memory_order_acquire)) {
        size_t used = rb_used(&h->tx);
        if (used == 0) {
            wait_tx(h, 100);
            continue;
        }
        size_t n = used > sizeof(tmp) ? sizeof(tmp) : used;
        rb_read(&h->tx, tmp, n);
        if (write_all(h, tmp, n) < 0)
            break;
    }
    return NULL;
}

static void *rx_thread_fn(void *arg)
{
    struct fs_handle *h = (struct fs_handle *)arg;
    uint8_t acc[FS_MAX_PACKET];
    size_t acc_len = 0;
    uint64_t last_ns = 0;
    uint8_t tmp[8192];

    while (!atomic_load_explicit(&h->stop, memory_order_acquire)) {
        uint64_t gap_ns = atomic_load_explicit(&h->idle_gap_ns, memory_order_relaxed);
        int timeout_ms;

        if (acc_len == 0) {
            timeout_ms = 20;
        } else {
            uint64_t elapsed = mono_ns() - last_ns;
            if (elapsed >= gap_ns) {
                commit_packet(h, acc, &acc_len);
                continue;
            }
            uint64_t remaining_ns = gap_ns - elapsed;
            timeout_ms = (int)(remaining_ns / 1000000ULL);
            if (timeout_ms <= 0)
                timeout_ms = 1;
            if (timeout_ms > 20)
                timeout_ms = 20;
        }

        struct pollfd pfd;
        pfd.fd = h->fd;
        pfd.events = POLLIN;
        pfd.revents = 0;
        int pr = poll(&pfd, 1, timeout_ms);
        if (pr < 0) {
            if (errno == EINTR)
                continue;
            break;
        }
        if (pr == 0) {
            if (acc_len > 0 && mono_ns() - last_ns >= gap_ns)
                commit_packet(h, acc, &acc_len);
            continue;
        }
        if (pfd.revents & (POLLIN | POLLHUP | POLLERR)) {
            ssize_t n = read(h->fd, tmp, sizeof(tmp));
            if (n > 0) {
                uint64_t now = mono_ns();
                size_t off = 0;
                while (off < (size_t)n) {
                    size_t space = FS_MAX_PACKET - acc_len;
                    if (space == 0) {
                        commit_packet(h, acc, &acc_len);
                        space = FS_MAX_PACKET;
                    }
                    size_t chunk = (size_t)n - off;
                    if (chunk > space)
                        chunk = space;
                    memcpy(acc + acc_len, tmp + off, chunk);
                    acc_len += chunk;
                    off += chunk;
                }
                last_ns = now;
            } else if (n < 0) {
                if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR)
                    continue;
                break;
            }
        }
    }
    if (acc_len > 0)
        commit_packet(h, acc, &acc_len);
    return NULL;
}

#endif

/* ------------------------------------------------------------------ */
/* Port open / close                                                   */
/* ------------------------------------------------------------------ */
#ifdef _WIN32
static int open_port(struct fs_handle *h, const char *port, int baudrate,
                     char *errbuf, int errlen)
{
    char full[512];
    if (strncmp(port, "\\\\.\\", 4) == 0)
        snprintf(full, sizeof(full), "%s", port);
    else
        snprintf(full, sizeof(full), "\\\\.\\%s", port);

    h->h = CreateFileA(full, GENERIC_READ | GENERIC_WRITE, 0, NULL,
                       OPEN_EXISTING, 0, NULL);
    if (h->h == INVALID_HANDLE_VALUE) {
        snprintf(errbuf, (size_t)errlen, "CreateFileA(%s) failed: %lu",
                 full, (unsigned long)GetLastError());
        return -1;
    }

    DCB dcb;
    memset(&dcb, 0, sizeof(dcb));
    dcb.DCBlength = sizeof(dcb);
    if (!GetCommState(h->h, &dcb)) {
        snprintf(errbuf, (size_t)errlen, "GetCommState failed: %lu",
                 (unsigned long)GetLastError());
        return -1;
    }
    dcb.BaudRate = (DWORD)baudrate;
    dcb.ByteSize = 8;
    dcb.Parity   = NOPARITY;
    dcb.StopBits = ONESTOPBIT;
    dcb.fBinary  = TRUE;
    dcb.fParity  = FALSE;
    dcb.fDtrControl = DTR_CONTROL_ENABLE;
    dcb.fRtsControl = RTS_CONTROL_ENABLE;
    if (!SetCommState(h->h, &dcb)) {
        snprintf(errbuf, (size_t)errlen, "SetCommState failed: %lu",
                 (unsigned long)GetLastError());
        return -1;
    }

    SetupComm(h->h, 1 << 16, 1 << 16);
    PurgeComm(h->h, PURGE_RXCLEAR | PURGE_TXCLEAR);

    COMMTIMEOUTS to;
    memset(&to, 0, sizeof(to));
    to.ReadIntervalTimeout         = MAXDWORD;
    to.ReadTotalTimeoutMultiplier  = 0;
    to.ReadTotalTimeoutConstant    = 0;
    SetCommTimeouts(h->h, &to);
    return 0;
}
#else
static speed_t baud_to_speed(int baud)
{
    switch (baud) {
        case 1200:   return B1200;
        case 2400:   return B2400;
        case 4800:   return B4800;
        case 9600:   return B9600;
        case 19200:  return B19200;
        case 38400:  return B38400;
        case 57600:  return B57600;
        case 115200: return B115200;
        case 230400: return B230400;
        case 460800: return B460800;
        case 921600: return B921600;
        default:     return B115200;
    }
}

static int open_port(struct fs_handle *h, const char *port, int baudrate,
                     char *errbuf, int errlen)
{
    h->fd = open(port, O_RDWR | O_NOCTTY | O_NONBLOCK);
    if (h->fd < 0) {
        snprintf(errbuf, (size_t)errlen, "open(%s) failed: %s",
                 port, strerror(errno));
        return -1;
    }

    struct termios tio;
    if (tcgetattr(h->fd, &tio) != 0) {
        snprintf(errbuf, (size_t)errlen, "tcgetattr failed: %s",
                 strerror(errno));
        return -1;
    }
    cfmakeraw(&tio);
    tio.c_cflag |= (CLOCAL | CREAD);
    tio.c_cflag &= ~(CSTOPB | PARENB | CSIZE);
    tio.c_cflag |= CS8;
    tio.c_cc[VMIN]  = 0;
    tio.c_cc[VTIME] = 0;
    speed_t sp = baud_to_speed(baudrate);
    cfsetispeed(&tio, sp);
    cfsetospeed(&tio, sp);
    if (tcsetattr(h->fd, TCSANOW, &tio) != 0) {
        snprintf(errbuf, (size_t)errlen, "tcsetattr failed: %s",
                 strerror(errno));
        return -1;
    }
    tcflush(h->fd, TCIOFLUSH);
    return 0;
}
#endif

/* ------------------------------------------------------------------ */
/* Public API                                                          */
/* ------------------------------------------------------------------ */
FS_EXPORT void *fs_open(const char *port, int baudrate, int idle_gap_ms,
                        char *errbuf, int errlen)
{
    if (!port || !errbuf || errlen <= 0)
        return NULL;
    errbuf[0] = '\0';

    struct fs_handle *h = (struct fs_handle *)calloc(1, sizeof(*h));
    if (!h)
        return NULL;

    rb_init(&h->rx, FS_RING_CAP);
    rb_init(&h->tx, FS_RING_CAP);
    if (!h->rx.buf || !h->tx.buf) {
        rb_destroy(&h->rx);
        rb_destroy(&h->tx);
        free(h);
        snprintf(errbuf, (size_t)errlen, "out of memory");
        return NULL;
    }
    atomic_store_explicit(&h->stop, 0, memory_order_relaxed);
    atomic_store_explicit(&h->idle_gap_ns,
                          (uint64_t)(idle_gap_ms > 0 ? idle_gap_ms : 0) * 1000000ULL,
                          memory_order_relaxed);
    h->rx_started = 0;
    h->tx_started = 0;

    if (sync_init(h) != 0) {
        rb_destroy(&h->rx);
        rb_destroy(&h->tx);
        free(h);
        snprintf(errbuf, (size_t)errlen, "sync init failed");
        return NULL;
    }

    if (open_port(h, port, baudrate, errbuf, errlen) != 0) {
        sync_destroy(h);
        rb_destroy(&h->rx);
        rb_destroy(&h->tx);
        free(h);
        return NULL;
    }

#ifdef _WIN32
    h->tx_thread = (fs_thread_t)_beginthreadex(NULL, 0, tx_thread_fn, h, 0, NULL);
    if (h->tx_thread) h->tx_started = 1;
    h->rx_thread = (fs_thread_t)_beginthreadex(NULL, 0, rx_thread_fn, h, 0, NULL);
    if (h->rx_thread) h->rx_started = 1;
#else
    if (pthread_create(&h->tx_thread, NULL, tx_thread_fn, h) == 0)
        h->tx_started = 1;
    if (pthread_create(&h->rx_thread, NULL, rx_thread_fn, h) == 0)
        h->rx_started = 1;
#endif

    return (void *)h;
}

FS_EXPORT void fs_close(void *handle)
{
    struct fs_handle *h = (struct fs_handle *)handle;
    if (!h)
        return;

    atomic_store_explicit(&h->stop, 1, memory_order_release);
    signal_rx(h);
    signal_tx(h);

    if (h->rx_started) {
#ifdef _WIN32
        WaitForSingleObject(h->rx_thread, 2000);
        CloseHandle(h->rx_thread);
#else
        pthread_join(h->rx_thread, NULL);
#endif
    }
    if (h->tx_started) {
#ifdef _WIN32
        WaitForSingleObject(h->tx_thread, 2000);
        CloseHandle(h->tx_thread);
#else
        pthread_join(h->tx_thread, NULL);
#endif
    }

#ifdef _WIN32
    if (h->h && h->h != INVALID_HANDLE_VALUE)
        CloseHandle(h->h);
#else
    if (h->fd >= 0)
        close(h->fd);
#endif

    sync_destroy(h);
    rb_destroy(&h->rx);
    rb_destroy(&h->tx);
    free(h);
}

FS_EXPORT int fs_write(void *handle, const void *data, int len)
{
    struct fs_handle *h = (struct fs_handle *)handle;
    if (!h || !data || len <= 0)
        return 0;
    if (rb_free(&h->tx) < (size_t)len)
        return -1;
    rb_write(&h->tx, (const uint8_t *)data, (size_t)len);
    signal_tx(h);
    return len;
}

FS_EXPORT int fs_read_packet(void *handle, void *buf, int buflen, int timeout_ms)
{
    struct fs_handle *h = (struct fs_handle *)handle;
    if (!h || !buf || buflen < 0)
        return -1;

    uint64_t deadline = now_ms() + (uint64_t)(timeout_ms > 0 ? timeout_ms : 0);

    for (;;) {
        if (atomic_load_explicit(&h->stop, memory_order_acquire))
            return -1;

        size_t used = rb_used(&h->rx);
        if (used >= 2) {
            uint8_t hdr[2];
            rb_peek(&h->rx, 0, hdr, 2);
            size_t len = (size_t)hdr[0] | ((size_t)hdr[1] << 8);
            if (used >= len + 2) {
                uint8_t dummy[2];
                rb_read(&h->rx, dummy, 2);
                size_t copy = len;
                if (copy > (size_t)buflen)
                    copy = (size_t)buflen;
                if (copy > 0)
                    rb_read(&h->rx, (uint8_t *)buf, copy);
                if (len > copy) {
                    uint8_t scratch[256];
                    size_t rem = len - copy;
                    while (rem > 0) {
                        size_t c = rem > sizeof(scratch) ? sizeof(scratch) : rem;
                        rb_read(&h->rx, scratch, c);
                        rem -= c;
                    }
                }
                return (int)copy;
            }
        }

        uint64_t now = now_ms();
        if (now >= deadline)
            return 0;
        int wait_ms = (int)(deadline - now);
        if (wait_ms > 100)
            wait_ms = 100;
        wait_rx(h, wait_ms);
    }
}

FS_EXPORT void fs_set_idle_gap_ms(void *handle, int ms)
{
    struct fs_handle *h = (struct fs_handle *)handle;
    if (!h)
        return;
    if (ms < 0)
        ms = 0;
    atomic_store_explicit(&h->idle_gap_ns,
                          (uint64_t)ms * 1000000ULL,
                          memory_order_relaxed);
}
