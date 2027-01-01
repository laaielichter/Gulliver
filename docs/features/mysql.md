# MySQL and MariaDB (metadata preview)

Install the optional driver: `pip install 'gulliver-mcp[mysql]'`. Configure a selected database using
`mysql://user@host:3306/db` (or `mariadb://`), with the password in `MYSQL_PASSWORD`.
TLS certificate and host verification are enabled; use `?ssl_ca=/path/to/ca.pem` for a private CA.
Use a database account with only the required metadata/read permissions.

```bash
gulliver --dsn mysql://user@host:3306/db inspect
gulliver --dsn mysql://user@host:3306/db inspect orders
```

Only table/column metadata in the configured database is supported. Queries use parameterized
information_schema reads in an explicitly read-only transaction. Table row and stored byte counts
can be estimated by the server and are not scan estimates. Views can have unknown counts.

User-provided SQL, including SELECT, plans, estimation, rehearsal, sampling and writes, is refused.
This is not full MySQL query guard support. Tests use mocked driver answers; no live server has
been tested in this stage.
