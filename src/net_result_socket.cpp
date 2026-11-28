#include "net_result_socket.hpp"

#include <algorithm>
#include <arpa/inet.h>
#include <cerrno>
#include <cstddef>
#include <cstdio>
#include <cstring>
#include <sys/stat.h>
#include <unistd.h>
#include <utility>

namespace cyberdeck {
namespace {
constexpr size_t header_size = 6;
constexpr size_t max_body_size = 192;
constexpr size_t delivered_cache = 16;

bool remove_stale_socket(const char* path, const sockaddr_un& address) {
    struct stat st{};
    if (lstat(path, &st) < 0) return errno == ENOENT;
    if (!S_ISSOCK(st.st_mode) || st.st_uid != geteuid()) {
        errno = EADDRINUSE;
        return false;
    }
    int probe = socket(AF_UNIX, SOCK_DGRAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (probe < 0) return false;
    const int rc = connect(probe, reinterpret_cast<const sockaddr*>(&address), sizeof(address));
    const int error = errno;
    close(probe);
    if (rc == 0 || error != ECONNREFUSED) {
        errno = rc == 0 ? EADDRINUSE : error;
        return false;
    }
    return unlink(path) == 0;
}
}

NetResultSocket::NetResultSocket(Transmit transmit) : transmit_(std::move(transmit)) {}
NetResultSocket::~NetResultSocket() {
    if (!path_.empty()) unlink(path_.c_str());
    if (fd_ >= 0) close(fd_);
}

bool NetResultSocket::listen_at(const char* path) {
    sockaddr_un address{};
    address.sun_family = AF_UNIX;
    if (strlen(path) >= sizeof(address.sun_path)) {
        errno = ENAMETOOLONG;
        return false;
    }
    strcpy(address.sun_path, path);
    fd_ = socket(AF_UNIX, SOCK_DGRAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (fd_ < 0 || !remove_stale_socket(path, address)) return false;
    const mode_t mask = umask(0177);
    const int rc = bind(fd_, reinterpret_cast<const sockaddr*>(&address), sizeof(address));
    umask(mask);
    if (rc < 0) return false;
    path_ = path;
    return true;
}

void NetResultSocket::reply(const Peer& peer, const std::string& text) {
    if (sendto(fd_, text.data(), text.size(), MSG_DONTWAIT | MSG_NOSIGNAL,
               reinterpret_cast<const sockaddr*>(&peer.address), peer.length) < 0) {
        fprintf(stderr, "Net result reply failed: %s\n", strerror(errno));
    }
}

bool NetResultSocket::receive() {
    uint8_t bytes[header_size + max_body_size];
    Peer peer;
    const auto len = recvfrom(fd_, bytes, sizeof(bytes), MSG_TRUNC,
                              reinterpret_cast<sockaddr*>(&peer.address), &peer.length);
    if (len < 0) {
        if (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) {
            perror("Reading net result socket");
        }
        return false;
    }
    if (peer.length <= offsetof(sockaddr_un, sun_path) || peer.length > sizeof(peer.address)) {
        fprintf(stderr, "Ignoring net result from unbound sender\n");
        return true;
    }
    uint32_t id = 0;
    if (len >= 4) memcpy(&id, bytes, sizeof(id));
    id = ntohl(id);
    const auto error = [&](const char* reason) {
        reply(peer, "ERROR " + std::to_string(id) + " " + reason);
    };
    if (!id || len < static_cast<ssize_t>(header_size) || len > static_cast<ssize_t>(sizeof(bytes))) {
        error("invalid-datagram");
        return true;
    }
    const uint16_t status = (static_cast<uint16_t>(bytes[4]) << 8) | bytes[5];
    if (status < 100 || status > 599) {
        error("invalid-http-status");
        return true;
    }
    NetResult result{id, status, {bytes + header_size, bytes + len}};
    const auto previous = std::find_if(delivered_.begin(), delivered_.end(),
                                       [id](const auto& item) { return item.request_id == id; });
    if (previous != delivered_.end()) {
        if (*previous == result) reply(peer, "DELIVERED " + std::to_string(id));
        else error("id-conflict");
    } else if (pending_) {
        if (pending_->result == result) pending_->peer = peer;
        else error(pending_->result.request_id == id ? "id-conflict" : "busy");
    } else {
        const auto now = Clock::now();
        pending_ = Pending{std::move(result), peer, now + std::chrono::seconds(30), now};
    }
    return true;
}

void NetResultSocket::service(bool radio_ready) {
    if (fd_ < 0) return;
    // Keep incoming Unix datagrams from starving UART input.
    for (unsigned i = 0; i < 4 && receive(); ++i) {}
    if (!pending_) return;
    const auto now = Clock::now();
    const auto id = pending_->result.request_id;
    if (now >= pending_->deadline) {
        reply(pending_->peer, "ERROR " + std::to_string(id) + " radio-timeout");
        fprintf(stderr, "Net result %u expired waiting for nRF ACK\n", id);
        pending_.reset();
    } else if (radio_ready && now >= pending_->retry) {
        if (transmit_(pending_->result)) {
            delivered_.push_back(std::move(pending_->result));
            if (delivered_.size() > delivered_cache) delivered_.pop_front();
            reply(pending_->peer, "DELIVERED " + std::to_string(id));
            pending_.reset();
        } else {
            pending_->retry = Clock::now() + std::chrono::milliseconds(500);
        }
    }
}
}
