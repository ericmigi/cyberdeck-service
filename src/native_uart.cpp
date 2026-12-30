#include "native_uart.hpp"

#include <algorithm>
#include <cerrno>
#include <cstdio>
#include <fcntl.h>
#include <poll.h>
#include <sys/ioctl.h>
#include <termios.h>
#include <unistd.h>
#include <utility>

namespace cyberdeck {
namespace {
using Bytes = NativeUart::Bytes;
constexpr size_t max_payload = 256;
constexpr size_t max_encoded = max_payload + 3;
constexpr uint8_t data_type = 0, ack_type = 1, request_type = 2, complete_type = 3;

Bytes encode(const Bytes& packet) {
    Bytes wire{0, 0};
    size_t code_at = 1;
    uint8_t code = 1;
    for (uint8_t byte : packet) {
        if (byte != 0) {
            wire.push_back(byte);
            if (++code < 255) continue;
        }
        wire[code_at] = code;
        code_at = wire.size();
        wire.push_back(0);
        code = 1;
    }
    wire[code_at] = code;
    wire.push_back(0);
    return wire;
}

Bytes decode(const Bytes& frame) {
    Bytes packet;
    for (size_t i = 0; i < frame.size();) {
        const auto code = frame[i++];
        const size_t count = code - 1;
        if (count > frame.size() - i) return {};
        packet.insert(packet.end(), frame.begin() + i, frame.begin() + i + count);
        i += count;
        if (code != 255 && i != frame.size()) packet.push_back(0);
    }
    return packet.size() <= max_payload + 1 ? packet : Bytes{};
}
}

NativeUart::NativeUart(EndpointCallback callback, std::function<void()> session_lost)
    : callback_(std::move(callback)), session_lost_(std::move(session_lost)) {}
NativeUart::~NativeUart() {
    if (fd_ >= 0) close(fd_);
}

bool NativeUart::open_uart(const char* path) {
    fd_ = open(path, O_RDWR | O_NOCTTY | O_CLOEXEC | O_NONBLOCK);
    if (fd_ < 0 || ioctl(fd_, TIOCEXCL) < 0) return false;
    termios tty{};
    if (tcgetattr(fd_, &tty) < 0) return false;
    cfmakeraw(&tty);
    tty.c_cflag &= ~(CSTOPB | CRTSCTS);
    tty.c_cflag |= CLOCAL | CREAD;
    if (cfsetispeed(&tty, B115200) < 0 || cfsetospeed(&tty, B115200) < 0 ||
        tcsetattr(fd_, TCSANOW, &tty) < 0) return false;
    return reset();
}

void NativeUart::discard_session(State state) {
    if (state_ == State::Open) {
        session_lost_();
        fprintf(stderr, "PPoG session closed\n");
    }
    state_ = state;
    verified_ = false;
    probe_attempts_ = 0;
    stream_.clear();
    waiting_ack_.reset();
    rx_seq_ = tx_seq_ = 0;
    ++generation_;
    retry_at_ = Clock::now() + std::chrono::seconds(1);
}

bool NativeUart::reset() {
    discard_session(State::RequestSent);
    return send_packet(request_type, {1});
}

// The peer accepts a zero-byte DATA payload without changing its PP message stream.
bool NativeUart::send_probe() {
    waiting_ack_ = tx_seq_;
    ++probe_attempts_;
    retry_at_ = Clock::now() + std::chrono::seconds(1);
    return send_packet(tx_seq_ << 3);
}

bool NativeUart::service_timer() {
    if (Clock::now() < retry_at_) return true;
    if (state_ != State::Open || probe_attempts_ >= 2) return reset();
    if (probe_attempts_ || !waiting_ack_) return send_probe();
    return true;
}

bool NativeUart::send_packet(uint8_t header, const Bytes& payload) {
    Bytes packet{header};
    packet.insert(packet.end(), payload.begin(), payload.end());
    const auto wire = encode(packet);
    const auto deadline = Clock::now() + std::chrono::milliseconds(500);
    for (size_t offset = 0; offset < wire.size();) {
        const auto n = write(fd_, wire.data() + offset, wire.size() - offset);
        if (n > 0) {
            offset += static_cast<size_t>(n);
            continue;
        }
        if (n == 0 || (errno != EAGAIN && errno != EINTR)) return false;
        if (Clock::now() >= deadline) return false;
        pollfd pfd{fd_, POLLOUT, 0};
        if (poll(&pfd, 1, 10) < 0 && errno != EINTR) return false;
    }
    return true;
}

void NativeUart::receive_messages(const Bytes& packet) {
    stream_.insert(stream_.end(), packet.begin() + 1, packet.end());
    size_t offset = 0;
    while (stream_.size() - offset >= 4) {
        const size_t len = (stream_[offset] << 8) | stream_[offset + 1];
        if (stream_.size() - offset - 4 < len) break;
        const uint16_t endpoint = (stream_[offset + 2] << 8) | stream_[offset + 3];
        const auto begin = stream_.begin() + offset + 4;
        callback_(endpoint, Bytes(begin, begin + len));
        offset += 4 + len;
    }
    stream_.erase(stream_.begin(), stream_.begin() + offset);
}

bool NativeUart::receive_packet(const Bytes& packet) {
    if (packet.empty()) return true;
    const auto type = packet[0] & 7;
    const uint8_t seq = packet[0] >> 3;
    if (type == request_type && seq == 0 && packet.size() == 2 && packet[1] == 1) {
        discard_session(State::PeerRequested);
        return send_packet(complete_type, {1, 1});
    }
    if (type == complete_type && seq == 0 && state_ != State::Open && packet.size() == 3 &&
        packet[1] && packet[2]) {
        if (state_ == State::RequestSent && !send_packet(complete_type, {1, 1})) return false;
        state_ = State::Open;
        return send_probe();
    }
    if (state_ != State::Open) return true;
    if (type == ack_type && packet.size() == 1 && waiting_ack_ == seq) {
        waiting_ack_.reset();
        tx_seq_ = (seq + 1) % 32;
        probe_attempts_ = 0;
        retry_at_ = Clock::now() + std::chrono::seconds(15);
        if (!verified_) {
            verified_ = true;
            fprintf(stderr, "PPoG session opened, ready\n");
        }
    } else if (type == data_type) {
        const bool expected = seq == rx_seq_;
        if (expected) rx_seq_ = (rx_seq_ + 1) % 32;
        // Cumulative ACK repeats the last accepted sequence for duplicates and gaps.
        if (!send_packet((((rx_seq_ + 31) % 32) << 3) | ack_type)) return false;
        if (expected) {
            if (!probe_attempts_) retry_at_ = Clock::now() + std::chrono::seconds(15);
            receive_messages(packet);
        }
    }
    return true;
}

bool NativeUart::poll_uart(int timeout_ms, int wake_fd) {
    if (!service_timer()) return false;
    pollfd fds[] = {{fd_, POLLIN, 0}, {wake_fd, POLLIN, 0}};
    const int ready = poll(fds, 2, timeout_ms);
    if (ready < 0) return errno == EINTR;
    if (!fds[0].revents) return true;
    if (fds[0].revents & (POLLERR | POLLHUP | POLLNVAL)) return false;
    uint8_t bytes[1024];
    const auto n = read(fd_, bytes, sizeof(bytes));
    if (n < 0) return errno == EINTR || errno == EAGAIN;
    if (n == 0) return false;
    for (ssize_t i = 0; i < n; ++i) {
        if (!bytes[i]) {
            const bool deliver = !discard_frame_ && !frame_.empty();
            const auto packet = deliver ? decode(frame_) : Bytes{};
            frame_.clear();
            discard_frame_ = false;
            if (deliver && !receive_packet(packet)) {
                // The rest of this read is lost: skip what remains of a frame it cut short.
                discard_frame_ = i + 1 < n && bytes[n - 1];
                return false;
            }
        } else if (!discard_frame_) {
            if (frame_.size() == max_encoded) discard_frame_ = true;
            else frame_.push_back(bytes[i]);
        }
    }
    return true;
}

// A pending ACK without a probe stops the idle probes, so a failed send starts the link over.
bool NativeUart::abandon() {
    reset();
    return false;
}

bool NativeUart::send_message_blocking(uint16_t endpoint, const Bytes& data) {
    if (!session_open() || data.size() > UINT16_MAX) return false;
    const auto generation = generation_;
    while (probe_attempts_) {
        if (!poll_uart(25) || generation != generation_) return false;
    }
    Bytes message{static_cast<uint8_t>(data.size() >> 8), static_cast<uint8_t>(data.size()),
                  static_cast<uint8_t>(endpoint >> 8), static_cast<uint8_t>(endpoint)};
    message.insert(message.end(), data.begin(), data.end());
    for (size_t offset = 0; offset < message.size(); offset += max_payload) {
        const auto end = std::min(message.size(), offset + max_payload);
        const Bytes payload(message.begin() + offset, message.begin() + end);
        waiting_ack_ = tx_seq_;
        for (unsigned attempt = 0; waiting_ack_ && attempt < 3; ++attempt) {
            if (!send_packet((tx_seq_ << 3) | data_type, payload)) return abandon();
            const auto deadline = Clock::now() + std::chrono::milliseconds(600);
            while (waiting_ack_ && Clock::now() < deadline) {
                if (!poll_uart(25)) return abandon();
            }
            if (generation != generation_) return false;
        }
        if (waiting_ack_) return abandon();
    }
    return true;
}
}
