# AX-15 — Import de fichiers & pièces jointes (chat)

> Vision : l'utilisateur dépose un fichier dans le chat (CSV, Excel, PDF,
> Word, texte, image…) et Axora l'exploite — comme ChatGPT, Gemini ou
> Claude. Chaque fichier appartient à un **espace de travail** (AX-14) :
> isolation par construction, suppression avec l'espace.

## 1. État des lieux

Aucune brique d'upload n'existe : pas de `UploadFile`, pas de stockage
fichiers, pas d'extraction. Le chat n'accepte que `message` +
`conversation_id` + `project_id`.

## 2. Options de stockage

| Option | Pour | Contre |
|---|---|---|
| **A. Disque local par projet** (`data/orgs/<org>/<project>/files/`) | Zéro infra, cohérent avec manifests/DB SQLite, isolation gratuite, backup = rsync | Ne passe pas à plusieurs serveurs sans NAS/volume partagé ; pas de CDN |
| **B. Object storage S3-compatible** (MinIO auto-hébergé, AWS S3, Wasabi, Backblaze B2, Scaleway) | Scale horizontale, URLs signées, lifecycle rules, versioning | Coût par GB + requêtes, une dépendance externe, credentials à gérer |
| **C. Hybride (recommandé)** | Port `FileStore` : impl locale V1 (dev/UAT), impl S3 V2 (PREPROD/PROD) — même pattern que `ConversationStore` | Deux implémentations à maintenir |

**Recommandation : C**, calquée sur le port `ConversationStore` d'AX-13.
La clé de stockage = `org_id/project_id/file_id` → l'isolationtenant est
structurelle, la migration S3 est un changement d'impl sans toucher l'API.

Pourquoi pas B d'emblée : en dev/UAT le disque local suffit et évite de
provisionner un bucket ; en PROD le volume partagé ou S3 devient
nécessaire dès le multi-instance.

## 3. Architecture proposée

```
POST /api/v1/files            → upload (multipart) → FileStore.put()
GET  /api/v1/files/{id}       → download (URL signée ou stream authentifié)
DELETE /api/v1/files/{id}     → suppression
GET  /api/v1/files            → liste par projet

ConversationMessage += file_ids[]  → le message porte ses pièces jointes
```

### Pipeline d'ingestion (à l'upload, async)

1. **Validation** : taille max (config, ex. 10 Mo V1 / 25 Mo ensuite),
   whitelist MIME (pdf, docx, xlsx, csv, txt, md, json, png/jpg),
   magic-bytes check (pas seulement l'extension)
2. **Scan** : optionnel V2 (ClamAV ou service managé)
3. **Extraction de texte** (job async, comme la compaction AX-13) :
   - `pypdf` / `pdfplumber` → PDF
   - `python-docx` → DOCX
   - `openpyxl` / `pandas` → XLSX (aperçu des premières lignes + feuille)
   - CSV/texte → direct (détection d'encodage)
   - images → pas d'OCR V1 (description multimodale plus tard si le LLM
     le permet — Gemini le fait nativement)
4. **Stockage extrait** : `extracted_text` (borné, ex. 200 Ko) +
   `extraction_status` (pending/ok/failed/unsupported) en table
   `axora_files` **dans la base projet** — comme `axora_messages`
5. **Contexte agent** : les fichiers du message sont injectés dans le
   prompt sous forme de sections `=== File: nom ===` (texte extrait
   borné) ; pour les gros volumes, l'agent utilise un outil
   `read_file(file_id, offset, limit)` paginé — évite de saturer la
   fenêtre de contexte (cohérent avec le bounded window AX-13)

### Cycle de vie

- Fichier = ressource **projet** : accès = rôle projet (viewer peut lire
  les fichiers et leur contenu extrait ? → décision : viewer = lecture
  oui, c'est cohérent avec son rôle read-only)
- Suppression : manuelle par uploader/admin projet, ou avec le projet
  (archive → drop différé AX-14)
- Rétention : suit la politique AX-13 T13.9 (par plan)

## 4. Limites & quotas (billing)

- Taille max/fichier et nb fichiers/message : par plan (Standard /
  Pro / Business) — même mécanisme que les crédits
- Stockage total par org : quota affiché dans `/account` (O4)
- Extraction = coût LLM ? Non — extraction = parsing local gratuit ;
  seule l'injection dans le prompt consomme des tokens (déjà bornée)

## 5. Sécurité

- Jamais de chemin filesystem dérivé du nom client → `file_id` UUID
- Isolation par préfixe `org/project/` + vérification rôle à chaque
  accès (pas de devinette d'URL)
- Télémétrie : qui a uploadé, quand, taille — dans `axora_files`

## 6. Phasage

- **F1** — Port `FileStore` + impl locale + table `axora_files` +
  endpoints upload/list/get/delete + validation MIME/taille
- **F2** — Extraction texte (pdf/docx/xlsx/csv/txt) + injection prompt
  + outil `read_file` paginé
- **F3** — Pièces jointes dans le chat UI (paperclip, preview, retry
  d'extraction) + quotas par plan
- **F4** — Impl S3 + scan antivirus + OCR/images + export

## 7. Estimation ordre de grandeur

- Stockage : 1M users × 50 Mo moyens = 50 To → S3 indispensable en PROD
  (~1 $/Go/mois → ~1 000 $/mois à cette échelle, à répercuter dans les
  plans Business ou facturé au stockage)
- Extraction : CPU local, négligeable à cette échelle si async borné
