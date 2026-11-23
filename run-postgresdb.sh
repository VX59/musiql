docker run -d --name musiql-db \
-e POSTGRES_USER=musiql \
-e POSTGRES_PASSWORD=12345 \
-e POSTGRES_DB=musiql \
-p 5432:5432 \
-v pgdata:/var/lib/postgresql/data \
musiql-db