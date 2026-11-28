# Builder image: stock Rust + the two static musl targets. rust-lld (shipped with rustup) links aarch64,
# so no cross gcc/zig is needed; musl targets bundle their own crt objects and libc.a.
FROM rust:1
RUN rustup target add x86_64-unknown-linux-musl aarch64-unknown-linux-musl
ENV CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_LINKER=rust-lld
