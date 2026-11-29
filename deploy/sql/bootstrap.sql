-- Run ONCE, as the RDS master user, after `terraform apply` creates the instance:
--   psql "host=<endpoint> dbname=postgres user=rl_master sslmode=require" \
--        -v owner_pw="<from secret receipt-ledger/db/owner>" -v app_pw="<from secret receipt-ledger/db/app>" \
--        -f deploy/sql/bootstrap.sql
-- Then, as rl_owner: rl migrate --app-role rl_app   (the "migrate" task in deploy/terraform/ecs.tf does this)

CREATE ROLE rl_owner LOGIN PASSWORD :'owner_pw' NOSUPERUSER NOBYPASSRLS NOCREATEROLE;
CREATE ROLE rl_app   LOGIN PASSWORD :'app_pw'   NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB;
GRANT rl_owner TO CURRENT_USER;   -- RDS: the master must be a member to create a database owned by rl_owner
CREATE DATABASE receipt_ledger OWNER rl_owner;
REVOKE rl_owner FROM CURRENT_USER;
\connect receipt_ledger
REVOKE ALL ON DATABASE receipt_ledger FROM PUBLIC;
GRANT CONNECT ON DATABASE receipt_ledger TO rl_app;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
