# Shared development app on EasyPanel

Target: `93.127.210.42`. SSH alias on Fabio's machine: `crm2-dev`, using the existing verified key/known-host file. No private key is stored in this repository.

EasyPanel location: project **hermes**, Compose service **crm2-dev**. The panel rejected a fourth project due to its project limit, so this isolated service lives in the existing project. It does not share databases, Redis, Evolution instances or volumes with the existing applications.

Expected routes:

- App/API/WebSocket: `https://hermes-crm2-dev.5tpiot.easypanel.host`.
- Signed storage downloads: `https://hermes-crm2-storage.5tpiot.easypanel.host`.
- EasyPanel: `https://www.powerupwebhooks.cloud` (or existing panel access).

## Definition and secrets

`compose.development.yml` is the panel's inline Compose source. `frontend.Dockerfile` builds Next.js standalone with explicit public HTTPS/WSS URLs and an internal API destination. `nginx.conf` sends `/api`, `/webhooks`, `/ws`, health and API docs to the backend and other requests to Next.js. Access logs are disabled to avoid storing query JWTs/signed URLs.

The panel creates the proxy-network override for `gateway` and `minio`. No host data ports are published. PostgreSQL, Redis, storage, beat state and Evolution data use dedicated named volumes. Worker concurrency and the API process count remain one in this Compose definition.

Environment values are generated on the VPS and saved in the panel's environment editor, plus root-only `/srv/crm2/ops/development.env`. `development.env.example` contains variable names only. Keep the encryption key stable across redeployments or existing channel credentials cannot be decrypted. Never copy `.env` files from a developer checkout into the deployed source.

Development login credentials are root-only at `/srv/crm2/ops/credentials.json`. Obtain them over SSH or another approved private channel. `bootstrap_development.py` provisions the designated account/workspace from JSON on stdin; it does not print the password or use the default seed account.

## Deployment procedure

1. Use an agreed source commit from the shared integration branch; review changes and back up CRM2 database/storage before migration or volume changes.
2. Stage clean source under `/srv/crm2/releases/<revision>` and the panel-mounted code source directory `/etc/easypanel/projects/hermes/crm2-dev/code/source`. Exclude every real environment file, private document, cache and dependency directory. The current host's release marker is `/srv/crm2/ops/source-revision`.
3. Set `SOURCE_DIR` to that directory in the panel environment. Use immutable matching image tags in `CRM2_REVISION`. Set the app/storage hostname build arguments before building; NEXT_PUBLIC values are compiled into JavaScript.
4. Update inline Compose source from this directory and deploy **through EasyPanel**. Do not launch an independent app stack that bypasses panel management. The deployment action builds backend/frontend, waits for PostgreSQL/Redis health, applies migrations once, and starts app/workers.
5. Review deployment output and service logs in the panel. Verify the migrate container exited zero and running services stay healthy. A failed migration must not be worked around by stamping or dropping application data.
6. Bootstrap only the designated development account when needed, then run `smoke_development.py /srv/crm2/ops/credentials.json` on the host. The script tests public HTTPS login/API, contact CRUD, storage upload/presign/download, WebSocket ping/pong, token refresh, a real queued Celery task and Evolution API reachability. It removes its contact/object fixtures.
7. Record actual revision, health status, test output and missing real-provider checks in a dated report. Changing a tag or restarting a container alone is not validation.

The local deployment implementation also fixes independent public HTTPS/internal HTTP storage URLs and a synchronous-helper await error in media upload. The unavailable, unused `litellm==1.51.0` pin was removed; AI routing remains unimplemented.

## Migration regression checks

`backend/tests/test_migration_upgrade.py` requires `CRM2_MIGRATION_TEST_URL` pointing to a **disposable PostgreSQL admin database** with CREATEDB privileges. It creates/drops only uniquely named test databases. Cover empty, representative local and QA histories and historical webhook payloads/new ORM inserts. Do not point it at production or use the normal application database as its admin database.

Historical migrations were made conditional on the equivalent schema already existing when joining independent roots. The merge keeps old webhook payloads but drops the obsolete column's NOT NULL requirement so current raw_payload-only writes work. Validate any deployed schema not represented in these fixtures separately; these tests are not a universal database repair tool.

## Recovery and testing limits

Redeploying a previous application image is possible from the panel, but schema changes and data restoration require their own compatibility review. Never remove volumes to fix a startup issue. Keep database and uploaded-file backups together and test restoration in an isolated environment before relying on them.

The app is a shared development instance. Delivery-domain features have not yet been implemented. Role/media isolation gaps in the existing backlog still apply; use test data. Real WhatsApp sending, receiving, QR pairing or Meta coexistence needs a designated number and provider setup. No real number should be connected or messaged without its owner's authorization.

The API opens one PostgreSQL listener per process. Attachment readiness, replayed messages and statuses, and operational notifications use references queued with `pg_notify` in the same transaction as the record they update. Each API delivers the event to its local WebSocket connections after checking workspace membership and record visibility. Other existing WebSocket events retain their process-local delivery. [PostgreSQL NOTIFY](https://www.postgresql.org/docs/16/sql-notify.html)

The inbox reloads the current list and open conversation when its socket reconnects or the database listener asks it to resync. The notification bell also refreshes on these events and retains its periodic API check. Reloading the inbox on reconnect leaves message read status alone. The database remains the source for message content and notification counts. [PostgreSQL LISTEN](https://www.postgresql.org/docs/16/sql-listen.html)

### Recuperação da privacidade após restaurar um backup

Gere um manifesto criptografado por workspace enquanto a origem ainda contém os registros de privacidade. Capture após pausar as alterações que precisam entrar na recuperação. Guarde o manifesto e a chave em armazenamento protegido, separado do backup que será restaurado. A captura lê um único snapshot do PostgreSQL. [Isolamento de transação do PostgreSQL](https://www.postgresql.org/docs/16/sql-set-transaction.html)

Restaure o backup num banco isolado com nome `crm_restore_<identificador>`, aplique as migrações e mantenha a API e os workers desconectados. Forneça `CRM_PRIVACY_SOURCE_DATABASE_URL` para captura, `CRM_PRIVACY_RESTORE_DATABASE_URL` para as operações sobre a cópia e `CRM_PRIVACY_RECOVERY_KEY` com uma chave independente de 32 bytes em base64. Use o nome do bucket de origem na configuração quando os anexos históricos tiverem essa informação. [Restauração com pg_restore](https://www.postgresql.org/docs/16/app-pgrestore.html)

Os comandos a seguir são executados na raiz do repositório. `CRM_REQUIRED_THROUGH` identifica, em ISO 8601 com fuso, o ponto até o qual as alterações de privacidade precisam estar cobertas pelo manifesto.

```bash
PYTHONPATH=backend python -m app.privacy_recovery capture --workspace "$CRM_WORKSPACE_ID" --output privacy.bundle
PYTHONPATH=backend python -m app.privacy_recovery replay --workspace "$CRM_WORKSPACE_ID" --manifest privacy.bundle --required-through "$CRM_REQUIRED_THROUGH"
PYTHONPATH=backend python -m app.privacy_recovery filter-storage --workspace "$CRM_WORKSPACE_ID" --manifest privacy.bundle --required-through "$CRM_REQUIRED_THROUGH" --inventory storage.jsonl --output allowed.jsonl
```

Prepare `storage.jsonl` com uma linha `{"key":"...","version_id":"..."}` por objeto ou versão do workspace no armazenamento de origem. A filtragem preserva a versão e o campo opcional `sha256`. Para a cópia, selecione a versão exata que corresponde ao backup do banco. Quando o objeto for sem versão imutável, informe o SHA-256 calculado quando o backup foi criado. Separe uma única versão selecionada por chave. [Leitura de versões no S3](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html)

Para copiar um workspace, prepare um bucket privado e vazio com nome `crm-restore-<identificador>`. Mantenha o destino desconectado da aplicação, dos workers e de outros escritores até a conclusão. Use as variáveis `CRM_PRIVACY_BACKUP_S3_{ENDPOINT,BUCKET,ACCESS_KEY,SECRET_KEY}` para o backup somente leitura e `CRM_PRIVACY_RESTORE_S3_{ENDPOINT,BUCKET,ACCESS_KEY,SECRET_KEY}` para o destino. Cada conexão aceita `REGION` e usa `us-east-1` por padrão. A origem deve permitir leitura dos objetos e versões selecionadas. O destino precisa permitir carga, leitura e listagem de versões e uploads pendentes. Configure `MINIO_BUCKET` com o nome do bucket lógico registrado no histórico enquanto executar a recuperação. [Listagem de versões](https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjectVersions.html) · [Listagem de uploads pendentes](https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListMultipartUploads.html)

```bash
PYTHONPATH=backend python -m app.privacy_recovery restore-storage --workspace "$CRM_WORKSPACE_ID" --manifest privacy.bundle --required-through "$CRM_REQUIRED_THROUGH" --inventory selected.jsonl --output storage-verified.json
```

O comando reaplica os bloqueios ao inventário, exige cobertura das chaves locais referenciadas em anexos prontos e copia as versões selecionadas. Releia a saída pela contagem, total de bytes e SHA-256 do conjunto verificado. A verificação lê cada objeto no destino após copiar a seleção inteira. A operação usa um arquivo temporário por objeto novo, com espaço de até o tamanho do maior objeto. Após a verificação, os vínculos reconhecidos no banco isolado passam a usar o bucket restaurado e deixam de carregar URLs assinadas antigas. Antes de abrir a cópia do CRM, configure-a para usar o novo bucket e confira um anexo preservado e um retirado.

Uma falha parcial deixa o bucket isolado sem comprovante. Para retomar com `--resume`, mantenha a mesma base e o mesmo destino. O comando verifica os objetos presentes contra o backup antes de aproveitar a cópia. Conteúdo divergente, versões inesperadas, marcadores de exclusão ou uploads incompletos exigem revisão do destino. Comprovantes de reaplicação que antecedem a impressão digital dos bloqueios exigem outra cópia do banco de backup.

Um manifesto antigo, vínculo inconsistente, retenção ativa ou conexão concorrente impede a reaplicação. Marcadores ausentes da origem, sistemas externos e chaves sem vínculo comprovável continuam sujeitos a revisão. Os backups originais continuam sujeitos à política de retenção.

#### Recuperação da implantação inteira

Use `capture-all` para obter um conjunto coerente dos workspaces na origem. A operação lê os marcadores numa única transação somente leitura e grava um manifesto criptografado por workspace. O arquivo `capture.complete.json` é gravado por último. Para agendar a captura, faça o agendador da implantação executar o comando com um diretório novo a cada vez, num volume protegido fora do ambiente do backup. Mantenha a chave em local independente dos manifestos e monitore a existência do índice e o código de saída. [Snapshots no PostgreSQL](https://www.postgresql.org/docs/16/transaction-iso.html#XACT-REPEATABLE-READ)

```bash
PYTHONPATH=backend python -m app.privacy_recovery capture-all --output "$CRM_PRIVACY_CAPTURE_DIR"
PYTHONPATH=backend python -m app.privacy_recovery restore-all --manifests "$CRM_PRIVACY_CAPTURE_DIR" --inventories "$CRM_PRIVACY_INVENTORY_DIR" --required-through "$CRM_REQUIRED_THROUGH" --output storage-verified.json
```

Em `CRM_PRIVACY_INVENTORY_DIR`, coloque um arquivo `<workspace>.jsonl` com as versões selecionadas para cada workspace presente no banco de backup. Use um arquivo vazio para um workspace sem objetos. `restore-all` exige os manifestos da mesma captura para todos os workspaces do banco restaurado. Workspaces criados depois do backup ficam fora do destino e entram na contagem `source_only_workspaces` do comprovante.

A recuperação em lote reaplica os bloqueios, atualiza os vínculos e grava a verificação de armazenamento de cada workspace numa única transação PostgreSQL. Use um diretório local existente para o comprovante. O arquivo é preparado durante a transação e publicado após o commit, por link atômico no mesmo volume. Se a publicação do arquivo for interrompida após o commit, a auditoria do banco contém a verificação e `--resume` pode conferir a cópia e gerar outro comprovante.

O bucket continua isolado se a cópia falhar. Com `--resume`, o comando confere o conteúdo já copiado e tenta novamente a restauração completa. Após o comprovante final, verifique no CRM restaurado um anexo permitido e um retirado de cada workspace antes de liberar a cópia. O agendamento de captura, o volume externo e a validação no MinIO da implantação ainda aguardam configuração no ambiente.
