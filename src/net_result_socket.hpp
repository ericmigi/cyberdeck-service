#pragma once

#include <chrono>
#include <cstdint>
#include <deque>
#include <functional>
#include <optional>
#include <string>
#include <sys/socket.h>
#include <sys/un.h>
#include <vector>

namespace cyberdeck {
struct NetResult {
    uint32_t request_id;
    uint16_t http_status;
    std::vector<uint8_t> body;
    bool operator==(const NetResult&) const = default;
};

class NetResultSocket {
public:
    using Transmit = std::function<bool(const NetResult&)>;
    explicit NetResultSocket(Transmit transmit);
    ~NetResultSocket();
    NetResultSocket(const NetResultSocket&) = delete;
    NetResultSocket& operator=(const NetResultSocket&) = delete;

    int fd() const { return fd_; }
    bool listen_at(const char* path);
    void service(bool radio_ready);

private:
    using Clock = std::chrono::steady_clock;
    struct Peer {
        sockaddr_un address{};
        socklen_t length = sizeof(address);
    };
    struct Pending {
        NetResult result;
        Peer peer;
        Clock::time_point deadline;
        Clock::time_point retry;
    };
    bool receive();
    void reply(const Peer& peer, const std::string& text);

    int fd_ = -1;
    std::string path_;
    Transmit transmit_;
    std::optional<Pending> pending_;
    std::deque<NetResult> delivered_;
};
}
