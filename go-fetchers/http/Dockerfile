# Fast HTTP fetch tier (no browser). One static binary.
FROM golang:1.27-alpine AS build
WORKDIR /src
COPY go.mod ./
COPY main.go ./
RUN CGO_ENABLED=0 go build -ldflags="-s -w" -o /go-http-fetcher .

# The binary needs no system around it, only the certificates.
FROM scratch
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
COPY --from=build /go-http-fetcher /usr/local/bin/go-http-fetcher
EXPOSE 8080
CMD ["/usr/local/bin/go-http-fetcher"]
