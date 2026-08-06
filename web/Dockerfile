FROM nginx:1.27-alpine

# The recovered client bundle. config.js is deliberately absent: it is rendered
# by the gateway at request time so it always carries the live local key.
COPY public/ /usr/share/nginx/html/
COPY nginx.conf /etc/nginx/conf.d/default.conf

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=4s --start-period=5s --retries=3 \
  CMD wget -qO- http://127.0.0.1:8080/index.html >/dev/null || exit 1
