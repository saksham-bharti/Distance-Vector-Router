FROM alpine:latest

# python3 for the routing daemon; iproute2 for the `ip route` command
RUN apk add --no-cache python3 iproute2

COPY router.py /app/router.py
WORKDIR /app

CMD ["python3", "router.py"]
