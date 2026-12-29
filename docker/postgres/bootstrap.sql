CREATE ROLE jobcopilot LOGIN PASSWORD 'jobcopilot';
CREATE DATABASE jobcopilot OWNER jobcopilot;
\connect jobcopilot
\ir init.sql
