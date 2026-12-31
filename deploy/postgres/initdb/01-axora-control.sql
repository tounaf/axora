-- Créé au premier démarrage du conteneur postgres (docker-entrypoint-initdb.d).
-- Base dédiée au control plane Axora SaaS (comptes, orgs, billing, audit).
SELECT 'CREATE DATABASE axora_control'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'axora_control')\gexec
