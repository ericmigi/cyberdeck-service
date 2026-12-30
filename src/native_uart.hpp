#pragma once

#include <chrono>
#include <cstdint>
#include <functional>
#include <optional>
#include <vector>

namespace cyberdeck {

// Stop-and-wait PPoUART v1 for the K230's local link. All calls run on the daemon thread.
class NativeUart {
public:
    using Bytes = std::vector<uint8_t>;
    using EndpointCallback = std::function<void(uint16_t, const Bytes&)>;
    NativeUart(EndpointCallback callback, std::function<void()> session_lost);
    ~NativeUart();
    NativeUart(const NativeUart&) = delete;
    NativeUart& operator=(const NativeUart&) = delete;

    bool open_uart(const char* path);
    bool poll_uart(int timeout_ms, int wake_fd = -1);
    bool verified() const { return verified_; }
    bool send_message_blocking(uint16_t endpoint, const Bytes& data);
    bool session_open() const { return state_ == State::Open; }

private:
    using Clock = std::chrono::steady_clock;
    enum class State { RequestSent, PeerRequested, Open };
    bool reset();
    bool abandon();
    bool service_timer();
    bool send_probe();
    bool send_packet(uint8_t header, const Bytes& payload = {});
    bool receive_packet(const Bytes& packet);
    void receive_messages(const Bytes& packet);
    void discard_session(State state);

    EndpointCallback callback_;
    std::function<void()> session_lost_;
    int fd_ = -1;
    State state_ = State::RequestSent;
    Clock::time_point retry_at_;
    Bytes frame_;
    Bytes stream_;
    bool discard_frame_ = true;
    uint8_t rx_seq_ = 0;
    uint8_t tx_seq_ = 0;
    std::optional<uint8_t> waiting_ack_;
    unsigned probe_attempts_ = 0;
    bool verified_ = false;
    unsigned generation_ = 0;
};
}
