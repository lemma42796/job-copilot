proxy_pass http://backend;
proxy_buffering off;
proxy_cache off;
gzip off;
# Project turn SSE sends a ping every 10 seconds.
proxy_read_timeout 45s;
