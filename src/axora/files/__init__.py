"""File attachments module (AX-15).

Port `FileStore` (local disk V1, S3-compatible V2) + `axora_files`
metadata table inside each project database — same isolation pattern as
`axora_conversations` (AX-13): a file belongs to exactly one workspace.
"""
