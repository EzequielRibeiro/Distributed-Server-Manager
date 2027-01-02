# Issue #928 — operational SSH preparation

This is an **explicit operator procedure**, not an installer or an update
authorization. Do not run PREPARE, apply or rollback on production using this
document. The read-only probe does not verify that all mutators are fenced.

## Prerequisites

* Independently review the exact candidate and verify its signed release bytes.
  Provision the official publisher trust anchor separately. Do not execute
  unverified downloaded Python as root.
* On the Controller and each standalone Agent, stage the nine modules listed
  in `MODULES` in `game_uptime_ssh_transport.py` from the same verified
  candidate in `/usr/local/libexec/capivara-dsm-928-agent/`. All ancestor
  directories and files must be root-owned, without group/other write
  permission, regular files with one link. No symlink, no automatic copy
  from the mutable installed Agent directory. Review existing snapshots
  instead of overwriting them during a pending transaction.
* Each Agent must have a root-owned 0600
  `/etc/capivara-dsm/agent-session-id` containing exactly its independently
  verified Agent ID followed by one newline.
* Controller: root-owned 0600 `/etc/capivara-dsm/agent-session-ssh-key` with a
  dedicated key, and root-owned 0600
  `/etc/capivara-dsm/agent-session-endpoints.json` mapping every expected
  standalone Agent ID to an object containing `host`, integer `port` and
  `host_key` (the exact independently verified ssh-ed25519 public host key,
  algorithm and base64 blob, no comment). Never learn pins by blindly
  trusting the first network connection. The inventory must not silently
  omit an offline Agent.
* If the existing SSH security policy permits, authorize **only** this
  dedicated Controller public key using a restricted forced command in the
  remote root authorized_keys file:
  ```text
  restrict,command="/usr/bin/python3 -I -S /usr/local/libexec/capivara-dsm-928-agent/game_uptime_ssh_transport.py --serve" ssh-ed25519 <DEDICATED_PUBLIC_KEY_BLOB>
  ```
  Do not enable root SSH globally, disable restrictions, enable password
  authentication or change firewall rules merely to make this probe succeed.
  A host incompatible with this policy remains blocked. The Controller's
  private key must never leave the Controller.

## Probe only

Run as root on the Controller using the reviewed snapshot and pass the complete
independently determined standalone Agent inventory (placeholder IDs below):

```sh
/usr/bin/python3 -I -S /usr/local/libexec/capivara-dsm-928-agent/game_uptime_ssh_transport.py --probe AGENT_ID_1 AGENT_ID_2
```

Exit 0 requires every pinned host to pass SSH authentication, its local ID
and a unique protocol challenge. Exit 2 means blocked. The probe never creates
a maintenance hold or pending journal, stops games, or authorizes an update.

The Hybrid Agent on the Controller must be accounted for by the local scope,
not probed as a standalone Agent unless independently deployed as such.
The installed-scope coordinator now also requires the Controller's
root-owned 0600 agent-session-id with its independently verified Hybrid ID.
Its root-only retained-scope primitive accepts the full independently
reviewed inventory and exact shared time window, validates the SSH endpoint
partition and retains the local and remote fences together. It is not an
operator entrypoint: do not invoke it to apply a release. Actual daemon
coverage, external-job fencing, production apply and installed terminal
release remain unverified. Keep no-drain blocked.

## Remaining operational admission boundary

The first supported no-drain operation is scoped to the Controller,
Dashboard, and Workers on one host. Standalone and local Hybrid Agents must
keep running on the same version. Agent code, game adapters, supervisors,
database changes, and incompatible dependencies require conventional
maintenance. The controller-side command store and its schema must remain
compatible with both versions throughout activation and rollback.

Controller unavailability during restart is expected. Commands retain their
IDs across heartbeat retries, and the Controller must commit a terminal
result and its console output together so a lost reply cannot duplicate the
output. This covers a Controller restart with the Agent still running.
Restarting an Agent that may have an unresolved command is outside this
scope.

The installed executor and its recovery now use the host's locks and journal.
Controller registry rows are checked locally. External Agents do not take
part in preparation or terminal release. The prior distributed journal format
requires administrative review and cannot be recovered as a host transaction.
Manual administrative operations that change DSM units, game state, or the
reviewed package are prohibited during the transaction.

The systemd adapter checks the hold across start, stop, restart, and any
post-stop reset-failed call. A split restart retains the same guard across
both actions. Read-only status and doctor calls remain available. The
Controller topology service takes the existing privileged helper lock before
reconciling units. A normal bootstrap must install the guarded service before
it can count as coverage.

Admission remains blocked until installed coverage is verified for Hybrid
callers and direct helper launches. These include unit materialization and
daemon-reload, native/DayZ operations, backup/restore, firewall, and customer
file-access helpers. An idle job queue and a settled topology service alone
do not verify these paths.

The coverage verifier compares pinned mutator source with the independently
installed updater snapshot, checks both Hybrid worker identities and helper
selectors, and verifies effective systemd fragments against the rendered
templates. Unknown helper units, drop-ins, and stale workers block admission.
Disposable CI can exercise the verifier without enrolling a host. Installing
the reviewed snapshot and proving coverage against the real installation
belong to the deployment phase.

A green CI is not permission to install or execute the no-drain updater.
The read-only review now separates preparation blockers from retained ACKs.
The installed owner checks preparation eligibility before creating a hold,
then requires the exact transaction-bound, authenticated retained scope
before product mutations or terminal release. Missing host evidence for
mutator coverage still blocks preparation. Compatibility and game inventory
must also be independently verified. Do not flip those flags
or manufacture receipts to bypass the gate. The existing signature was for
an earlier candidate, not the current HEAD. The first fence-aware release
changes systemd/Agent/updater code and may require separately approved
maintenance; never fall back to a draining update automatically.

The read-only preflight consumes the root-owned schema-2
`operational-inputs.json` beside the signed release. The installed transaction
owner provisions it under the updater admission mutex. The record contains the
independent candidate and baseline archive SHA-256 values, installed version,
Controller and Agent wire contracts, exact local game inventory and process
witnesses, Controller and Worker process identities, and the versioned
supervisor SHA-256. The executor re-reads it under retained admission. Remote
Agent and game evidence is collected by the authenticated transaction protocol.

From the root-owned updater snapshot, run:

```bash
owner=/usr/local/libexec/capivara-dsm-928-updater/update-manager
payload=/var/lib/capivara-dsm-928/reviewed-release/payload
/usr/bin/python3 -I -S -B "$owner/game-uptime-installed-transaction.py" --provision-operational-inputs
/usr/bin/python3 -I -S -B "$owner/game-uptime-preflight.py" /opt/dsm "$payload"
/usr/bin/python3 -I -S -B "$owner/game-uptime-installed-transaction.py" "$payload"
```

Execute the third command only in the authorized validation window after
reviewing signatures, exact file plan, and real inventory. If the operation
returns a transaction requiring recovery, use the original transaction ID and
reviewed payload with the installed owner's recovery entrypoint. Record the
outcome, both hosts' process identities, and terminal hold state.

The restart candidate in the file plan does not establish service ownership
or claim a rollback result. Ownership comes from the retained service
inventory and fixed restart operation. Before mutating files, the executor
verifies the journal's original bytes. It checks the resulting bytes and
restart receipts at the terminal boundary.

The original Controller/Worker/alert identity and registry/queue inventory
are now bound to the same transaction across reconnects. A missing or changed
witness blocks recovery. This is additional evidence, not proof of live
coverage, expiry/reboot recovery, or Python control-plane restart compatibility.

The installed transaction owner also has an internal `--recover TRANSACTION_ID`
entrypoint. It validates the original canonical journal and signed payload,
reacquires the original unexpired scope, verifies terminal bytes or rolls
back a prepared mixed file state, and never renews a lease. It remains
blocked by missing positive retained operational guarantees. Do not run it
against production during this implementation phase; expired, rebooted,
missing or partially released scopes still require explicit manual review.

## Installed baseline and bootstrap bundle (B.2)

A conventional installation can legitimately retain configuration, backup and
runtime-state files, apply owner-execute mode to shell scripts, and create
Python bytecode. Never erase these files to satisfy a classifier. The installed
baseline must be the **exact previously signed** archive and payload, with its
manifest, provenance, signature and independently reviewed commit, under
`/var/lib/capivara-dsm-928/installed-baseline`. The installed manifest must match
that archive. Only exact unchanged signed entries can explain installer mode
normalization. Local configuration exceptions require explicit independent
review in root-private `local-overrides.json` (mapping approved paths to
`{"mode": decimal_mode, "sha256": "digest"}`); no credential contents and no
automatic enrollment. A changed release default remains blocking. The baseline
must be advanced to the next verified signed release after a successful
transaction and terminal release, never after rollback. Retain prior evidence.

After successful conventional maintenance, a previous signed baseline can
remain stale. From the independently audited, already published root updater
snapshot, explicitly reconcile only the current installed signed release:

```bash
sudo python3 -I -S -B /usr/local/libexec/capivara-dsm-928-updater/update-manager/game-uptime-installed-transaction.py --reconcile-conventional-baseline EXPECTED_ARCHIVE_SHA256
```

The fixed `reviewed-release` must contain that exact previously installed
signed archive and independently reviewed commit, not the next candidate.
Use the independently approved archive digest. The existing update mutex,
hold/recovery check, signed inventory reconciliation, and atomic history
retention apply. No product file, configuration, game unit or backup is
changed; this operation does not grant operational no-drain admission.
The exact non-executable legacy `bin/dsm` transport marker (mode 0644 and
pinned content digest) remains in the signed archive and retained baseline.
Only its documented absence from the installed product is normalized; a
different, executable, changed, or unexpectedly retained member still blocks.
If any check fails, preserve the old baseline and review the blocker; never
edit version files, clear recovery evidence or enroll new overrides to pass.

The control-plane services must start with `PYTHONPYCACHEPREFIX=/dev/null` and
`PYTHONDONTWRITEBYTECODE=1`; the installed owner checks the actual Controller
and Worker processes before activation and after restart/rollback. Existing
in-tree caches for unchanged source must match a fresh compile byte for byte.
A cache for changed source, an unverified cache or a symlink remains blocking;
the file engine checks affected cache paths without removing them. Resolve
such a cache during separately approved conventional maintenance, preserving
it for review outside the product tree. `-B` alone does not prevent cache reads.

From independently verified, root-owned audited source, with no pending hold,
run `python3 -I -S -B game-uptime-bootstrap-stage.py`. It verifies the fixed
reviewed signed release and stages an updater snapshot, nine matching Agent
modules, signed baseline and versioned supervisor under a new private
`bootstrap-stage-*` directory. It never publishes the bundle. The staging
receipt is not an ACK or installation authorization. During the approved
maintenance window, retain the earlier root-owned snapshots, publish the two
new snapshots at their fixed libexec paths, and validate exact byte identity.
Do not replace snapshots with active helper/SSH sessions or an unfinished
transaction. Publish the baseline only for the exact installed release and
keep older pinned supervisor versions. Review and publish the root-owned
`supervisor-versions/active-pin.json` alongside its immutable matching file.
The normal Minecraft Java materializer then renders the pinned path. Existing
units must be reconciled during maintenance and actually restarted on that
revision; merely reloading a future ExecStart does not prove the live process
uses it. Admission now checks the running kernel argv as well as systemd.

For a standalone VPS, build the separate Linux Agent artifact from the same
reviewed commit and version, independently verify its origin and digest and
use the normal Agent updater with rollback and heartbeat validation. Stage the
Agent's nine audited SSH modules from the verified DSM source and retain its
existing trust identity. Do not replace a running Agent as part of a compatible
Controller no-drain transaction; record the Agent and DayZ PIDs independently
before and after the later Controller update. A missing or unhealthy Agent,
unresolved job or incompatible wire contract must be investigated, not hidden
by omitting it from the registry. No release is published by this procedure.


### Legacy YARA-X delivered records (local PostgreSQL Hybrid only)

A delivered row is not proof of execution, failure or cancellation. Never
replay or expire it merely because it is old. The Hybrid worker persists a
single local result; consume any matching terminal result normally. Inspect
the local engine/rules state, journal and detached process inventory, and
record the operator's evidence reference before declaring the outcome unknown.

After conventional installation of the reviewed v23 release and its new
Controller admission inode, run the independently signed root-owned copy of
`game-uptime-yarax-reconcile.py --database <active-db> --operation <id>`
(repeat --operation for each exact reviewed ID). Preview acquires the updater,
Controller admission and HTTP, and Hybrid worker locks; it performs no write.
The tool is intentionally limited to local PostgreSQL, the pinned local Hybrid,
and no independently active Agent credentials. It refuses a matching local
result, a running/ambiguous result, a changed row, or an unfinished transaction.
If the operator has independently verified the absence of detached work and
reviewed the actual local state, repeat with `--confirm <review_sha256>
--evidence <operator-reviewed-reference>`. The exact unchanged delivered rows
are marked failed with outcome unconfirmed (not an assertion the action failed),
preserving the prior timestamps and review evidence. No command is replayed.
Do not place secrets in the evidence reference. This is a separately approved
conventional maintenance operation, not a distributed ACK or release admission.
If any precondition fails, keep the rows blocking and investigate; do not
manually change status or bypass the fence.

### Bootstrap transacional de rc.12 e rc.9

O comando independente `game-uptime-bootstrap.py` publica os snapshots do
updater, do endpoint Agent híbrido e do supervisor. O baseline do Controller
corresponde ao pacote legado instalado. A identidade do candidato continua
vinculada ao pacote assinado em `reviewed-release`. A transação é específica
para o Controller rc.12 e o Agent standalone rc.9 do contrato revisado.
Quando um bootstrap anterior omitiu o endpoint híbrido, a publicação
corretiva preserva o journal anterior e usa um novo pedido. Primeiro resolva
qualquer hold ou recuperação pendente. Use o mesmo pacote de bootstrap
assinado nos dois hosts. Depois do recibo terminal dos dois hosts, guarde o
pacote de bootstrap e aprovisione separadamente o candidato mínimo em
`reviewed-release`.

Em laboratório, instale a árvore auditada em
`/usr/local/libexec/capivara-dsm-928-bootstrap` com arquivos e diretórios
protegidos por root. Coloque os pacotes DSM legados verificados e seus
payloads em `bootstrap-legacy-controller` e `bootstrap-legacy-agent` sob
`/var/lib/capivara-dsm-928`, conforme o papel do host. Cada diretório usa
o mesmo formato assinado do baseline. O Agent também valida o manifesto
do pacote standalone rc.9 e todos os módulos Python instalados.

A via direta de D-Bus/systemd usa autorização polkit. O instalador Hybrid
rc.12 concede ao usuário DSM operações sobre units de jogos sem passar
pela admissão HTTP ou pelo lock do Worker. Provisione a proteção
independente com `install-admin-gate controller` ou
`install-admin-gate agent`, sempre com `python3 -I -S -B` e a cópia
auditada. O bootstrap sonda a regra carregada pelo polkit e verifica uma
recusa para o verbo `stop` com `pkcheck` usando uma unit fictícia. A
sondagem não executa nenhuma operação systemd. Execute reconciliação
administrativa manual de topologia pela via `admin-topology controller`,
que usa o lock de helpers e a admissão persistente. O acesso root direto
a systemd e à árvore de instalação é parte da fronteira administrativa.
Outros agendadores ou automações precisam passar pela via protegida.

O Controller usa uma chave dedicada e um inventário de endpoints
`bootstrap-agent-ssh-key` e `bootstrap-agent-endpoints.json` em
`/etc/capivara-dsm`, com o mesmo formato e permissões dos pins SSH já
usados pelo #928. A chave pública usa este comando forçado em cada Agent,
com a identidade local em `agent-session-id`:

```text
restrict,command="/usr/bin/python3 -I -S -B /usr/local/libexec/capivara-dsm-928-bootstrap/update-manager/game-uptime-bootstrap.py witness agent" ssh-ed25519 <PUBLIC_KEY>
```

1. Execute `prepare agent` nos participantes standalone e
   `prepare controller` no Controller. O hold e o sentinela persistente
   fecham a admissão. O comando aguarda os locks dos mutadores e retorna
   erro se surgirem processos, units, agendamentos ou fontes sem
   cobertura verificável. Filas, processos, units e jogos são conferidos
   sob exclusividade. A prova dos Agents usa SSH autenticado e refaz a
   verificação dos locks enquanto a sessão está aberta.
2. Execute `apply controller` enquanto todos os Agents continuam
   preparados. Depois, execute `apply agent` em cada standalone. O
   comando exige o recibo original, o mesmo inventário e a janela
   vigente. Os snapshots anteriores ficam preservados junto aos destinos.
3. Após uma interrupção, execute `recover` para o mesmo papel e no
   mesmo boot. Mantenha os Agents preparados até concluir a recuperação
   do Controller. Se houver intenção de aplicação, a recuperação
   restaura apenas os estados registrados. Uma evidência divergente,
   um reboot ou a ausência de um participante mantém o bloqueio para
   revisão. O sentinela persistente sai por último, após o recibo terminal.

O comando não reinicia serviços, altera units de jogos, aplica a release
DSM, muda o estado de #1068 ou autoriza `update.sh --no-drain`.

### Procedimento final da PR #1165 em homologação isolada

Use as réplicas de Horizon (Controller e Agent híbrido rc.12) e VPS (Agent
standalone rc.9). Registre boot ID, PID, ticks de início e hash das units dos
jogos em ambos os hosts, incluindo o supervisor Minecraft e seu filho.
Compare ao final com a captura do mesmo boot. Use a árvore auditada de
bootstrap da PR para os comandos abaixo e preserve os pacotes e baselines
assinados que já foram verificados. Compare os snapshots publicados com o
bootstrap corretivo assinado antes de decidir se precisam ser republicados.

```bash
bootstrap=/usr/local/libexec/capivara-dsm-928-bootstrap/update-manager/game-uptime-bootstrap.py
python3 -I -S -B "$bootstrap" provision-locks controller       # Horizon
python3 -I -S -B "$bootstrap" install-bytecode-policy agent    # VPS
python3 -I -S -B "$bootstrap" check-ready controller           # Horizon
python3 -I -S -B "$bootstrap" check-ready agent                # VPS
```

`provision-locks` usa os provisionadores oficiais para recriar somente os
inodes ausentes. O próprio `prepare` repete o provisionamento, inclusive
após reboot. O modo explícito também serve antes de usar o executor já
publicado. Na VPS, a política idempotente deriva os comandos systemd dos
fragmentos autenticados da rc.9 e usa `-B` inclusive nas chamadas isoladas.
Ela recarrega as definições do systemd sem reiniciar serviços. Os
fragmentos originais, os módulos e as referências assinadas são preservados.
A presença de bytecode ou de um override divergente continua bloqueando a
verificação.

Para homologar a nova aquisição de travas pelo executor, os snapshots do
updater precisam conter o código da CI final. Gere o pacote privado do
commit exato com `release/build_release.sh <commit-ci> <diretório-privado>`.
Use o assinador autorizado `release/sign_official_release.py` com a chave
já ancorada, o tar, o manifesto e o mesmo commit. Registre commit e SHA-256
do tar, pois o bootstrap anterior também usa a versão rc.14. Preserve
os recibos anteriores e os baselines legados. Prepare o mesmo pacote
privado assinado em `reviewed-release` nos dois hosts com a árvore extraída,
o manifesto, os sidecars e `reviewed-commit`. Execute na ordem:

```bash
python3 -I -S -B "$bootstrap" prepare agent       # VPS
python3 -I -S -B "$bootstrap" prepare controller  # Horizon
python3 -I -S -B "$bootstrap" apply controller    # Horizon
python3 -I -S -B "$bootstrap" apply agent         # VPS
```

O primeiro `prepare` da VPS rearma a transação recuperada
`51daf0377b7e32e1e944dadba6aa1ffb` se o journal, o recibo terminal, a
árvore assinada arquivada e os fingerprints de destino e candidato
concordarem. O journal vai para o diretório irmão com sufixo
`-recovered-<id>`. O candidato anterior fica associado ao ID no mesmo
filesystem. Qualquer marcador pendente ou divergência bloqueia a rotação.
Em Horizon, o mesmo comando pode arquivar a transação cancelada
`039c141b650f1b13901c55115b694215`.

Se a verificação inicial encontrar trabalho, aguarde sua conclusão com
a admissão aberta. Uma tentativa nova que falha ainda em `request.json`
grava o cancelamento e libera os próprios marcadores. Se o Controller
falhar antes de preparar e a VPS já estiver preparada, execute
`recover agent` na VPS no boot original e volte a `check-ready` nos dois
hosts. Se o Controller já tiver preparado ou iniciado a aplicação,
recupere primeiro o Controller enquanto os Agents continuarem preparados.
Preserve os recibos e use o mesmo insumo de bootstrap até o estado terminal.

Depois de confirmar a publicação corretiva nos dois hosts, use os
artefatos originais da **2.0.133-rc.21.homolog.928** em
`reviewed-release` de Horizon. O commit revisado é
`90f14bddd972289bda94ff05403e5c44616e3ba5` e o SHA-256 do tar é
`129954c8aa97123a8057b037b9f034cfde8d0c15135619800f2a10ebe34d95e3`.
Reaproveite a evidência anterior de aplicação e rollback do candidato e
confirme novamente a proveniência ancorada no host. O plano executável
esperado contém somente `dashboard/web/help.css`, `release-manifest.json`
e `version`. A rc.20 integral permanece fora deste procedimento.

```bash
owner=/usr/local/libexec/capivara-dsm-928-updater/update-manager
payload=/var/lib/capivara-dsm-928/reviewed-release/payload
python3 -I -S -B "$owner/game-uptime-installed-transaction.py" --provision-operational-inputs
python3 -I -S -B "$owner/game-uptime-preflight.py" /opt/dsm "$payload"
python3 -I -S -B "$owner/game-uptime-installed-transaction.py" "$payload"
```

Somente o executor instalado pode admitir a transação. Em caso de
interrupção, preserve o payload e use `--recover <id>` no mesmo executor.
Registre o estado terminal, os recibos distribuídos, os hashes finais, a
liberação dos marcadores e a comparação dos processos de jogo nos dois
hosts. A CI valida o código em ambiente descartável. O aceite distribuído
depende dessa evidência das réplicas.

## #1162 — diagnóstico histórico de uma transação interrompida

Após a futura instalação autorizada do snapshot que contém este diagnóstico,
o operador pode apontar ao ID original da transação (32 hexadecimais):

```bash
owner=/usr/local/libexec/capivara-dsm-928-updater/update-manager
python3 -I -S -B "$owner/game-uptime-installed-transaction.py" --inspect-recovery <id>
```

A inspeção é somente leitura; funciona mesmo quando a janela original
expirou ou o boot do Controller mudou, sem exigir que o payload revisado
ainda exista. Compara admissão, manifesto de participantes, marcadores de
fase, journal de produto, evidência de boot, sentinelas e arquivo terminal
local quando presentes. Retorna `inspection_only` (código 2 deliberado),
incluindo bloqueios, sem publicar autorização. A leitura não constitui
snapshot distribuído atômico, não verifica o estado atual dos produtos,
daemons, jogos nem dos participantes remotos e não prova que os holds
foram liberados. Arquivo terminal local não substitui recibos remotos.

O diagnóstico também observa o journal imutável `dsm928-product-files.json`
sem abrir o produto instalado. `product_journal_binding_state` distingue
ausência, journal criado antes do relatório, conflito de identidade/plano,
conflito de digest e correspondência com o digest do relatório.
`product_journal_sha256_observed` contém apenas o digest; nenhum byte
de produto do journal sai da inspeção. A leitura usa a custódia de arquivo
root-only e é repetida para rejeitar deriva durante a observação.
Mesmo `report_digest_matched` não verifica os arquivos instalados, não
reconstrói um relatório ausente, não autoriza rollback e não libera holds.

O campo `historical_quiescence_receipts` correlaciona o ACK local e os ACKs
remotos gravados pelo Controller com o inventário imutável de admissão,
ID de transação, digest da release, janela original e hash do ACK interno.
`historical_match` significa somente correspondência histórica; `missing`
indica ausência de recibo. Divergência de conteúdo bloqueia a inspeção.
`current_remote_quiescence_verified` permanece falso, mesmo se todos os
recibos históricos coincidirem. O protocolo de sessão só persiste novos
ACKs recebidos após validar a resposta integral da sessão; recibos antigos
não demonstram que essa validação foi concluída.

Não usar como aprovação de `--recover`, não renovar lease, não executar
novo PREPARE/APPLY, não recriar o marcador de /run e não excluir sentinelas.
O fluxo de recuperação executável continua aceitando exclusivamente a
janela original válida e suas proteções preexistentes. A reconciliação
operacional **mutável** após expiração/reboot permanece bloqueada de forma geral.
As continuações implementadas a seguir concluem somente liberações já
confirmadas e arquivadas, standalone ou Controller/Hybrid. A recuperação
de produto/decisão não terminal e a criação de novo arquivo após expiração
permanecem bloqueadas.

Para inspecionar também os recibos terminais dos Agents standalone, usando
o inventário imutável, as identidades SSH pinadas e o comando autorizado
já existente:

```bash
python3 -I -S -B "$owner/game-uptime-installed-transaction.py" --inspect-distributed-recovery <id>
```

A consulta exige o snapshot atualizado e compatível em todos os hosts.
Utiliza challenge independente por sessão, não requer lease válido e não
abre PREPARE, RECOVER ou RELEASE. Compara a decisão terminal do Controller
com terminal, confirmação global, arquivo e sentinelas no Agent. Um Agent
inacessível ou incompatível aparece como `blocked_or_unreachable`; não é
excluído do inventário. `archive_matched_sentinels_remaining` evidencia
uma liberação incompleta, e `archive_matched_sentinels_absent` indica somente
a correspondência dos artefatos e ausência observada das sentinelas.
Nenhum estado comprova fencing atual, integridade do produto, PIDs,
liberação global ou autorização de recuperação. Não usa a consulta para
limpar sentinelas, reemitir decisões ou renovar o lease.


### Continuação local de liberação já arquivada (standalone, após expiração)

O operador root deve obter a inspeção distribuída do Controller e revisar
o campo `expected_terminal_confirmation_sha256` para a decisão original.
Não é uma autorização automática. O novo comando é local ao Agent standalone,
não disponível na sessão SSH remota `--serve`, e não deve ser utilizado em
produção sem homologação e autorização operacional independente:

```bash
python3 -I -S -B -X pycache_prefix=/dev/null /usr/local/libexec/capivara-dsm-928-agent/game_uptime_ssh_transport.py --finalize-archived-recovery <id> <confirmation-sha256>
```

Só aceita lease expirado, identidade local pinada, decisão/confirmação/arquivo
íntegros e exatamente correspondentes à transação, inventário e digest
revisados, além dos ACK e testemunhos originais. Exige a disponibilidade dos
três locks **já provisionados** (admissão de update, finalização Agent e helpers)
e verifica inventário de trabalhos systemd/cron e identidade atual dos jogos
e daemon enquanto os retém. Não provisiona locks, não recria a sentinela
volátil e não altera a janela de lease. Os testemunhos originais permanecem
intactos; após reboot, a identidade atual jamais comprova continuidade dos PIDs
originais.

Apenas continua a ordem original de remoção, com fsync do diretório a cada
passo: marcador volátil, binding, inventário, sentinela pendente por último.
Uma ordem impossível, arquivo ausente, conflito ou evidência alterada bloqueia.
Uma interrupção pode ser retomada com o mesmo ID e digest; se nada resta,
o resultado é `archived_release_already_complete` sem novas exclusões.
A decisão, confirmação, arquivo terminal e testemunhos não são apagados.
Falha após uma exclusão não recria sentinelas; reexecute somente após revisão
dos recibos e nova inspeção. Não autoriza atualizar ou reiniciar jogos,
recuperar produto, liberar Controller/Hybrid, criar decisão, liberar Agent
sem arquivo terminal, ou declarar liberação global. O fluxo normal de
recuperação e as proteções de produção continuam inalterados.


#### Homologação automatizada isolada

O ensaio opt-in `tests/update_game_uptime_archived_release_rehearsal_test.py`
executa a rotina instalada de finalização em um chroot privado e temporário;
mantém as implementações reais de flock, validação de arquivos de root,
unlink e fsync. Exercita bloqueio independente dos três locks, finalização
após perda do marcador volátil, integridade de binding, permissão e symlink,
lock ausente sem provisionamento, e interrupção abrupta após cada fsync com
retomada e idempotência. Os registros terminais e os inodes dos locks intactos
são conferidos. As observações de systemd/daemon/jogos são simuladas, sem
inspecionar serviços do host; isso não constitui prova de uptime de jogos
ou homologação SSH em hosts reais.

O workflow de diagnóstico executa o ensaio no runner descartável. Em um
laboratório Linux com user namespaces habilitados, também pode ser executado
sem elevar privilégios no host:

```bash
CAPIVARA_DSM928_ARCHIVED_RELEASE_E2E=1 unshare -Ur python3 -B tests/update_game_uptime_archived_release_rehearsal_test.py
```


### Continuação local de liberação já arquivada (Controller/Hybrid)

O root do Controller deve revisar a inspeção distribuída e utilizar o
`local_archive_sha256` original (não o digest de confirmação do standalone).
Não é uma autorização automática:

```bash
python3 -I -S -B -X pycache_prefix=/dev/null "$owner/game-uptime-installed-transaction.py" --finalize-archived-controller-recovery <id> <local-archive-sha256>
```

O novo caminho não usa `--recover`, não cria arquivo terminal e não modifica
o produto. Exige lease expirado, admissão e journal terminais íntegros,
arquivo local exato, ACKs históricos completos e testemunhos originais,
incluindo sequência válida de intent/receipt de restart quando aplicável.
Retém os locks preexistentes de admissão do updater, admissão HTTP, HTTP,
nove Workers e as duas famílias Hybrid. Não provisiona locks. Verifica
identidade corrente dos processos, inventário PostgreSQL e filas,
topologia, cobertura dos callers gerenciados, systemd/cron, política de
cache quando aplicável, digest do journal de produto e reconciliação com
baseline assinado (para outcome verified, também exige o digest da release).
O testemunho dos PIDs antigos não é substituído.

Todos os Agents standalone do inventário original precisam responder via
SSH pinado com terminal, confirmação e arquivo exatos e sentinelas ausentes.
A consulta é repetida antes de remover a sentinela persistente; falha ou
conflito mantém o bloqueio. Essa confirmação é uma observação sequencial
adicional, não fencing remoto simultâneo nem renovação de lease.
Conclui apenas a sequência de liberação já iniciada, fsync a cada remoção,
pending sempre por último. Uma reexecução com o mesmo digest não remove
novamente sentinelas já ausentes. Se falhar após uma remoção, não recria
sentinelas nem modifica evidência terminal. Sem arquivo local anterior,
sem confirmação remota completa, com outro transaction ID ou com drift do
produto, não permite mutação. Não autoriza implantação ou alterações em
produção; homologação operacional equivalente permanece obrigatória.


#### Arquivamento de terminal sem arquivo local (Controller/Hybrid)

O caminho separado `--archive-terminal-controller-recovery <id> <report-sha256>`
exige revisão administrativa do digest do relatório terminal original.
Não use o digest do pacote nem o digest de um arquivo de outro Agent.
O arquivo deve estar ausente, os quatro sentinelas originais presentes
e canônicos, o lease expirado e o boot original inalterado. Exige também
a identidade original dos jogos locais, todos os ACKs históricos e as
mesmas verificações presentes na finalização já arquivada, incluindo
vinculação do journal de produto ao plano e relatório (ou sua ausência
no modo admission-only), baseline assinado e confirmação SSH de arquivo
terminal e sentinelas ausentes em todos os Agents standalone.

Sob os 14 locks existentes, a criação exclusiva e durável registra
somente as quatro evidências sobreviventes e a decisão terminal original.
Não recria sentinelas, não estende lease e não libera nenhum bloqueio.
O retorno `terminal_controller_archive_created` informa o digest do
arquivo para revisão posterior. A finalização já arquivada continua
sendo uma ação distinta, com nova validação. Se uma interrupção deixar
arquivo parcial, ele não é sobrescrito; permanece necessária revisão
administrativa. Arquivo existente, perda de marcador, troca de boot,
mudanças de identidade ou falta de confirmação remota bloqueiam este
caminho. Não há autorização de atualização live/no-drain.

#### Arquivamento terminal após reboot do Controller/Hybrid

O caminho explícito `--archive-rebooted-terminal-controller-recovery <id> <report-sha256>`
atende resultados terminais comprovados, lease expirado,
boot diferente do testemunho original, marcador volátil ausente e os
três sentinelas persistentes originais presentes e canônicos. Um reboot
por si só não é prova da decisão, da perda do marcador nem de uptime.
O relatório, o journal e a versão instalada devem continuar vinculados
à release assinada; a sequência de testemunhos, os ACKs originais,
os 14 locks preexistentes, a estabilidade dos jogos atualmente ativos
e as confirmações SSH dos Agents são revalidados. Perda de qualquer
sentinela persistente ou presença do marcador bloqueiam.

Para `verified`, a versão instalada deve corresponder à release de
destino. Para `rolled_back` e `recovered_rollback` no modo
`product_transaction`, as novas admissões schema 2 registram
`baseline_sha256` antes de PREPARE (revalidado sob os locks originais).
É obrigatório que o baseline atual autenticado tenha exatamente esse
digest anterior, distinto do alvo, com reconciliação completa do
inventário instalado. Cada entrada `before` do journal original deve
corresponder aos bytes/mode do baseline assinado e do produto instalado,
com UID/GID e metadados íntegros. O arquivo de reboot vincula também
o digest da admissão original e o do baseline anterior; ambos são
revalidados na finalização. Não é executado um novo rollback.
Admissões schema 1 permanecem legíveis, porém não autorizam rollback
pós-reboot, pois não fixaram o digest anterior. Modo admission-only e
resultados que ainda não são terminais continuam fora desse recorte.

O formato distinto `DSM928ArchivedControllerRebootHold` contém somente
os bytes dos três registros efetivamente observados, o digest do
testemunho original e os IDs de boot original e observado. Não fabrica
conteúdo do marcador ausente. Não modifica os jogos, renova lease,
provisiona locks, nem remove sentinelas. A inspeção informa o tipo e
digest do arquivo. Uma finalização separada com o digest revisado
pode remover binding e inventário, sempre mantendo pending por último
e repetindo a verificação remota. O marcador deve permanecer ausente;
se reaparecer, a operação bloqueia. Outro reboot não substitui nem
reescreve o testemunho original. Não há comprovação de continuidade
dos PIDs pré-reboot nem autorização live/no-drain. A homologação
operacional em hosts reais continua necessária.

#### Aborto de admissão expirada sem aplicação do produto

A operação explícita `--record-expired-admission-abort <id> <admission-sha256>`
registra somente um relatório terminal local `recovered_rollback`
(`admission_only`), quando a fase PREPARE original foi integralmente
registrada, mas nenhum journal de produto, relatório, marcador de
aplicação, arquivo de liberação ou intent/receipt de restart existe.
O digest da admissão schema 2 é retornado pela inspeção; ele fixa
o baseline assinado anterior e o inventário original. Exige todos
os ACKs históricos, testemunhos original de jogos e daemon,
os três sentinelas persistentes canônicos, e marcador volátil
compatível com o boot (presente no mesmo boot, ausente em outro).
Admissão legada, preparação incompleta ou estado ambíguo bloqueiam.

Sob os 14 locks preexistentes, reconcilia a árvore instalada com
o baseline original autenticado, observa estabilidade dos jogos
e dos serviços atuais, e exige consulta SSH autenticada a todos
os Agents originais com todos os sentinelas correspondentes e
nenhum terminal, confirmação ou arquivo. Essas consultas são
observações sequenciais, não uma nova retenção distribuída.
Revalida as evidências antes da gravação exclusiva e não sobrescreve
relatório existente, inclusive em caso de falha parcial de gravação.

O retorno `expired_admission_abort_recorded` não libera holds,
não emite decisão remota, não renova lease, não executa rollback
de produto e não comprova continuidade de uptime pré-reboot.
A reconciliação da decisão e liberação dos Agents fora da janela
original ainda requer uma operação separada; transações com
aplicação iniciada continuam bloqueadas. Sem autorização de
publicação ou implantação.

#### Reconciliação de aplicação iniciada e produto já integralmente restaurado

A operação explícita `--record-expired-restored-product <id> <prepared-report-sha256>`
atende uma transação file-only em fase `apply_started`, com relatório
original `prepared`, journal de produto correspondente, admissão schema 2
e lease expirado. O digest revisado do relatório é retornado pela inspeção
em `local_report_sha256`. Exige as proteções históricas e correntes do
aborto de admissão, mas aqui o apply e o journal devem existir. Não
aceita restart requerido, intent/receipt de restart, estado manual,
journal incompatível, sentinela faltante ou conflito remoto.

O baseline original assinado deve corresponder à árvore instalada
inteira; cada estado `before` do journal deve coincidir com o baseline
e a instalação (bytes, mode, UID/GID, metadados). Um produto misto,
parcialmente aplicado, integralmente atualizado ou divergente bloqueia.
Sob os 14 locks preexistentes, após confirmação SSH corrente de todos
os Agents originais ainda pendentes, preserva em arquivo exclusivo
`expired-restored-product-witness.json` o relatório preparado exato e
os digests da admissão, baseline, journal e relatório terminal pretendido.
Revalida o estado e os Agents antes de substituir atomicamente o
relatório pelo resultado local `recovered_rollback`. Se houver
interrupção após gravar o testemunho, uma nova execução exige que
ele corresponda exatamente e revalida tudo; não o sobrescreve.

O retorno `expired_restored_product_recorded` não executa rollback de
arquivos, não remove sentinelas, não emite decisão remota, não renova
lease e não comprova continuidade de uptime pré-reboot. A recuperação
de produto efetivamente misto ou aplicado e a liberação remota
pós-expiração continuam bloqueadas. Não autoriza implantação.

#### Plano verificável para produto parcialmente aplicado

A inspeção explícita `--inspect-expired-mixed-product <id> <prepared-report-sha256>`
usa as mesmas evidências do cenário file-only com apply iniciado,
relatório preparado, ausência de intent/receipt de restart e admissão
schema 2. Exige autenticação independente do baseline anterior e do
alvo original, ambos vinculados aos digests do histórico, com inventário
completo. Cada entrada do journal deve ter bytes e mode iguais ao
respectivo lado assinado, UID/GID e metadados atuais íntegros, ordem
original e caminho permitido. O estado instalado deve corresponder
exatamente a before ou after para cada entrada; terceiros estados,
mudanças não previstas e substituição do alvo bloqueiam.

A reconciliação verifica uma projeção do estado original apenas em
memória, sem substituir qualquer arquivo. A diferença projetada para
o alvo precisa ser exatamente o conjunto admitido. Retém os 14 locks
locais existentes e revalida observações SSH de todos os Agents
originais, estabilidade corrente e evidências; retorna classificação
`all_before`, `mixed` ou `all_after`, ordem inversa restrita às
entradas ainda after, e digest determinístico do plano vinculado;
nenhum byte de arquivo é divulgado. Retorno `mixed_product_rollback_plan_only`
continua usando código de saída 2 (inspeção, não autorização), com
`rollback_authorized=false` e `current_remote_fences_retained=false`.
Não modifica produto, journal, sentinelas ou lease. Uma observação
SSH sequencial não é fencing simultâneo: a execução real do rollback
continua bloqueada até haver protocolo de retenção distribuída,
checkpoint e prova operacional equivalente, sem renovar a lease.
Nenhuma alteração em hosts reais integra este ensaio.

#### Homologação Controller/Hybrid em chroot

O mesmo ensaio opt-in valida o owner do Controller em diretório privado com
os 14 flocks reais (admissão updater, dois HTTP, nove Workers, dois Hybrid),
contidos independentemente, e interrupção abrupta após cada fsync. Verifica
lock/inode e evidências imutáveis, reconciliação real dos bytes do baseline
de fixture, journal original, e preservação de pending quando o Agent
deixa de responder na última checagem. A prova de assinatura, PostgreSQL,
systemd e consultas SSH são injetadas; não atesta esses serviços em hosts
reais. No runner descartável, os locks do Controller têm UID/GID distintos
reais. Para reproduzir localmente em user namespace de um único UID, onde
chown para uma segunda identidade não é permitido, o ensaio pode simular
somente os metadados de dono dos inodes de lock explicitamente identificados:

```bash
CAPIVARA_DSM928_ARCHIVED_RELEASE_E2E=1 CAPIVARA_DSM928_MAPPED_ROOT_FIXTURE=1 unshare -Ur python3 -B tests/update_game_uptime_archived_release_rehearsal_test.py
```

Essa opção é restrita ao ensaio, exige mapeamento unitário, não é habilitada
pela CI e não modifica o código de produção. A homologação distribuída consolida Controller/Hybrid e dois Agents
standalone, cada um com arquivos, locks e processo em chroot independente.
O protocolo real de inspeção (inventário e pins de fixture, identidade,
challenge, escopo, decisão e resposta correlacionada) trafega por sockets
duplex independentes; somente o estabelecimento SSH é substituído. O ensaio
simula perda do marcador volátil de reboot, interrupções abruptas após
fsync, indisponibilidade de participante antes da primeira verificação e
antes da remoção de pending, e retomada idempotente. Verifica preservação
das evidências e dos inodes de lock nos três participantes. Nenhum lease
é renovado, nenhum produto é alterado e nenhuma capacidade de no-drain
é autorizada.

Limites: não executa autenticação SSH real, reboot do SO, assinatura
criptográfica real, nem serviços PostgreSQL/systemd reais. A recuperação
aqui exige arquivo terminal preexistente e não cobre recuperação de
transações não terminais ou atualização de Agents. Não é autorização de
produção; a #1096 permanece HOLD.
