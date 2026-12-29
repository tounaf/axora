"""Tenant resolution & provisioning (AX-12 P0).

Each account owns: a dedicated business database + a semantic manifest +
an isolated runtime (semantic service, dynamic schema, tools, agent).
`TenantResolver` is the port; `TenantManager` caches runtimes in-process.
"""
