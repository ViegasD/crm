# GUTO e CRM no mesmo WhatsApp

O mesmo número poderá receber e responder nos dois produtos. Cada empresa concede acesso aos workspaces escolhidos. O remetente e o produto de origem acompanham os envios para que as duas caixas de entrada possam mostrar a mesma conversa.

## O que reaproveitar

- O GUTO já abre o Embedded Signup e valida o número autorizado no servidor. Também inscreve o aplicativo para receber eventos da conta, verifica a assinatura da Meta, enfileira os webhooks e trata histórico, mídia, status e ecos do WhatsApp Business. Bases no GUTO `86a5906` em `frontend/js/whatsapp-setup.js`, `server/app/routers/whatsapp_admin.py`, `server/app/routers/official_whatsapp_webhook.py` e `server/app/whatsapp_worker.py`.
- O CRM já tem caixa de entrada, adaptadores Meta e Evolution e infraestrutura de processamento e reentrega. Base `ca2616d`, com os pontos de integração em `backend/app/webhooks/whatsapp/meta.py`, `backend/app/channels/whatsapp/meta_cloud.py` e `backend/app/services/message_service.py`.
- A Meta permite escolher um callback de mensagens por conta WhatsApp Business. Uma troca no nível da conta pode afetar outros números da mesma conta. A verificação de Tech Provider e a revisão das permissões do aplicativo são etapas distintas. [Callback por conta](https://www.postman.com/meta/whatsapp-business-platform/request/l6a09ow/override-callback-url) · [Tech Providers](https://developers.facebook.com/docs/development/release/tech-providers/)

## Contrato inicial

1. O roteador autentica o corpo recebido da Meta e resolve cada evento pelo aplicativo Meta, conta WhatsApp Business e ID do número. Percorre todas as entradas do lote. Cada entrega é vinculada a um workspace autorizado de um produto. Número desconhecido fica isolado e só gera contagem operacional.
2. Cada produto autentica seu usuário e apresenta a identidade do workspace ao roteador usando a própria credencial de serviço. Uma permissão explícita por número e workspace autoriza o envio. GUTO e CRM podem obter essa permissão para o mesmo número.
3. O envio tem chave de idempotência por número, produto e workspace. Repetir o mesmo pedido reaproveita o registro. Requisições distintas de dois atendentes são dois envios intencionais. A confirmação do provedor associa o ID da mensagem ao pedido e gera uma entrega para cada caixa autorizada, incluindo a de origem.
4. Status de entrega seguem a identidade da mensagem. Exibir ou abrir a conversa atualiza a leitura interna da caixa. Uma confirmação de leitura ao WhatsApp é uma ação própria. Se os dois produtos tiverem automação, só um será o responsável pela resposta automática por número.

## Onde os serviços ficam

- **VPS `hermes-prod`.** Hospeda o GUTO e receberá o roteador em um serviço independente. O roteador terá sua própria fila persistente e entregará eventos ao GUTO pela rede interna da VPS e ao CRM por HTTPS autenticado. Cada destino tem seu próprio registro de entrega e de tentativas. Assim, uma indisponibilidade do CRM permite reentregar seus eventos enquanto o GUTO segue recebendo.
- **VPS `crm2-dev`.** O CRM já roda no EasyPanel em `hermes / crm2-dev`. Reusar essa instalação, com os volumes e a chave de criptografia existentes. O CRM enviará as solicitações de resposta ao roteador por HTTPS autenticado. Os bancos, Redis e credenciais de cada serviço ficam no seu ambiente.
- **Migração da Meta.** Primeiro validar o roteador com destinos de teste nos dois servidores. Depois ativar somente uma conta piloto. Guardar a configuração anterior do callback dessa conta para poder voltar a usá-la.

### Base conferida em 9 de dezembro de 2026

O endpoint de saúde do CRM no EasyPanel respondeu `ok` e o do GUTO respondeu `healthy`. O CRM instalado descende da `main` do `ViegasD/crm` (`ca2616d`). As imagens ainda carregam a tag `8014fa7`. O marcador de deploy e os arquivos conferidos em execução, incluindo os ajustes de mídia e as dependências do worker, correspondem a `42c653d`, com 13 commits adicionais sobre a `main`. Usar essa revisão como referência para compatibilidade de deploy. Os 12 testes sintéticos do contrato passaram em uma cópia temporária dos adaptadores dessa revisão. O teste cobriu o contrato de roteamento, sem executar os servidores.

## Etapas

- [x] Implementar o contrato em `backend/app/channels/whatsapp/shared_routing.py` e exercitá-lo com dados sintéticos em `tests/test_whatsapp_shared_routing.py`.
- [x] Reservar os envios e persistir as entregas em PostgreSQL. A autorização de cada vínculo vem da configuração privada do roteador. Cada confirmação de envio registra as entregas correspondentes na mesma transação. A confirmação do provedor reconcilia um timeout por status assinado e identificador opaco.
- [x] Conectar a fila do roteador à caixa do CRM e à entrada do GUTO. O escopo do workspace é validado nos dois produtos. O piloto cobre texto enviado nos dois sentidos, status e observações dos envios do celular. Históricos continuam no GUTO. Os anexos de saída do GUTO podem aparecer no CRM como descrição, sem disponibilizar seu conteúdo pelo roteador. O envio pelo CRM compartilhado aceita texto.
- [x] Adicionar a autorização do número pela Meta no CRM com sessão de uso único, confirmação de permissões e verificação do vínculo do número com a conta. O canal autorizado aguarda ativação. A configuração de domínios e permissões da Meta fica para o piloto real.
- [ ] Experimentar com um número de teste. Validar duplicatas, lote com números diferentes, falhas e recuperação, revogação de acesso, status fora de ordem e envios feitos a partir dos dois produtos. Depois, migrar somente a conta piloto, com retorno ao callback anterior definido.

O CRM verifica a associação do usuário ao workspace antes de abrir a sala do WebSocket. A persistência de mensagens independentes continua disponível quando o módulo opcional de fluxos está ausente. Este piloto usa dados fictícios e mantém a configuração atual das duas VPSs e da Meta.

## Implantação para um piloto autorizado

1. Publicar os adaptadores com a lista `WHATSAPP_ROUTER_CONNECTION_IDS` vazia. Usar a instalação do EasyPanel com os ajustes de deploy da revisão `42c653d`. Validar o fluxo direto de cada produto.
2. Na VPS do GUTO, criar um banco PostgreSQL dedicado e um usuário do roteador com acesso apenas a esse banco. Usar `services/whatsapp_router/compose.yaml` com `WHATSAPP_ROUTER_DATABASE_URL`, `WHATSAPP_ROUTER_SETTINGS_PATH` e `WHATSAPP_ROUTER_NETWORK`. O arquivo de configuração, no formato de `settings.example.json`, fica fora do Git e legível pelo UID 10001 do contêiner. Restringir o acesso ao diretório e ao banco. A configuração inicial pode ter as listas de números e produtos vazias.
3. Configurar um host HTTPS para o roteador no proxy. Expor a rota assinada `/webhooks/meta/{alias}` e a rota autenticada `/internal/v1/send`, restrita aos servidores dos produtos quando a rede permitir. O log de acesso deve omitir a query da validação do webhook. Manter a inspeção da fila em `/internal/v1/queue` na rede de operação.
4. Nos dois produtos, configurar `WHATSAPP_ROUTER_META_APP_ID`, `WHATSAPP_ROUTER_URL`, `WHATSAPP_ROUTER_TOKEN` (credencial de envio) e `WHATSAPP_ROUTER_INBOUND_TOKEN` (credencial de entrega). Para a autorização no CRM, usar `CRM_META_SIGNUP_ENABLED=1`, `CRM_META_SIGNUP_CONFIG_ID` de Embedded Signup v4, `CRM_META_SIGNUP_APP_SECRET` e a chave de criptografia já provisionada pelo CRM. Confirmar os domínios e as configurações de login da Meta. [Embedded Signup v4](https://developers.facebook.com/documentation/business-messaging/whatsapp/embedded-signup/version-4)
5. Obter autorização para o mesmo número nos workspaces participantes. Conferir o aplicativo Meta, o ID da conta, o ID do número e os identificadores dos dois canais. Cadastrar esse vínculo na configuração privada e nas listas de conexões dos produtos. Escolher explicitamente o produto que pode responder automaticamente. No CRM, a ativação autenticada é `POST /api/v1/internal/whatsapp-shared/activate` com `workspace_id`, `connection_id`, `app_id`, `waba_id` e `phone_number_id`. O cliente usa o token de entrega do CRM.
6. Só migrar o callback depois do teste sintético e com consentimento para um número piloto. Se o callback for alterado por conta WhatsApp Business, conferir todos os números da conta antes da alteração. Salvar o callback anterior e verificar a entrega em ambos os produtos. Em caso de rollback, restaurar o callback e pausar novas solicitações no roteador até reconciliar as pendentes. O GUTO mantém no roteador qualquer envio já reservado, mesmo com a conexão removida da lista. O CRM só chama o roteador para a fila existente, sem tentar envio direto.

Envios sem confirmação ficam preservados para consulta de status. A expiração de sete dias remove o texto pendente do roteador, mas preserva sua chave de idempotência. As entregas concluídas mantêm só seus identificadores pelo período de deduplicação.

## Validação sintética

- 22 testes do CRM e do roteador passaram nas bases GitHub e EasyPanel. A suíte usa PostgreSQL descartável para o fluxo entre CRM e roteador, simula a Meta e registra as entregas destinadas ao GUTO. O adaptador do GUTO tem testes próprios para autenticação, escopo, fila de entrada e envio pelo roteador.
- O cadastro no CRM foi verificado com o SDK simulado, navegação pelo menu e confirmação por teclado em 390 e 1440 pixels. O canal novo aparece pausado até receber a ativação.
- O Compose foi validado com valores fictícios. O teste com um número real e a publicação nas VPSs seguem pendentes.
