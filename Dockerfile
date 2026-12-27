FROM golang:1.27-alpine AS builder
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/snappy-attendance ./cmd/server

FROM alpine:3.21
RUN apk add --no-cache ca-certificates tzdata
ENV TZ=Asia/Shanghai \
    APP_MODE=cloud \
    SNAPPY_DATA_DIR=/app/data \
    PORT=8080
WORKDIR /app
COPY --from=builder /out/snappy-attendance /app/snappy-attendance
VOLUME ["/app/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD wget -qO- http://127.0.0.1:8080/api/health/ || exit 1
ENTRYPOINT ["/app/snappy-attendance"]
