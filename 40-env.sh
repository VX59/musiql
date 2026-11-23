cat > 40-env.sh <<'EOF'
#!/bin/sh
cat > /usr/share/nginx/html/env.js <<EOT
window.__ENV__ = {
  MUSIQL_API_URL: "${MUSIQL_API_URL}",
  MEDIA_INGESTION_API_URL: "${MEDIA_INGESTION_API_URL}"
};
EOT
EOF