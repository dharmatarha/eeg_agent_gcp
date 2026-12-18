# Same-origin unprivileged Nginx ingress proxy (:8080) for multi-container Cloud Run
FROM nginxinc/nginx-unprivileged:1.27-alpine

COPY nginx.conf /etc/nginx/nginx.conf

EXPOSE 8080

CMD ["nginx", "-g", "daemon off;"]
