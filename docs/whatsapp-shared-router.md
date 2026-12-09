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
- [ ] Persistir autorizações, fila de entrada, fila de envio e entregas por destino em PostgreSQL. Registrar cada envio confirmado e suas entregas na mesma transação. Separar tentativas por destino e tratar timeout de envio como entrega incerta até reconciliação.
- [ ] Conectar os endpoints internos às caixas de entrada do CRM e do GUTO. Cada aplicação aplica as permissões locais e deduplica a entrega. O GUTO mantém suas regras de histórico e coexistência. Mídia e histórico ganham uma verificação própria antes de serem habilitados para a segunda caixa.
- [ ] Adaptar a autorização do Embedded Signup do GUTO ao CRM, com verificação de posse e vínculo ao workspace. Confirmar na configuração da Meta os domínios, permissões e identidade da solução usada pelo CRM antes de ativar.
- [ ] Experimentar com um número de teste. Validar duplicatas, lote com números diferentes, falhas e recuperação, revogação de acesso, status fora de ordem e envios feitos a partir dos dois produtos. Depois, migrar somente a conta piloto, com retorno ao callback anterior definido.

Antes de conectar a caixa do CRM, exigir a associação do usuário ao workspace no WebSocket. O handler atual valida o token e recebe o ID da sala sem essa checagem. Confirmar também a execução da persistência de mensagens novas. Ela referencia `app.services.flow_executor`, ausente na base examinada. Pontos em `backend/app/websocket/handlers.py` e `backend/app/services/message_service.py`.

O primeiro commit cobre a decisão de roteamento e as autorizações de envio usando identidades sintéticas. A integração com as caixas, a persistência e os callbacks da Meta são etapas de implementação.
