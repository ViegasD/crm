# Atendimento e operação no CRM

Base de implementação `eae5cfe`, na cópia de trabalho `crm-whatsapp-easypanel`. O levantamento do Fiber Desk de 10/12/2026 define o escopo. O GUTO é referência para reaproveitar comportamentos, componentes compatíveis e regras já verificadas.

| Entrega | Encadeamento | Critério de aceite |
| --- | --- | --- |
| Fluxos | Editor → validação → simulação → execução → encaminhamento | Reabrir o mesmo grafo. Simular sem efeitos. Repetir um evento sem duplicar execução ou envio. |
| WhatsApp | Cadastro existente → roteador → caixa de entrada → fila de envio | Isolar workspace, número e dono da automação. Conferir texto, mídia, modelos, janela e estados de entrega. |
| Contexto | Conversa → vínculo confirmado → contato, serviço, demanda, agenda e fatura | Exibir apenas registros autorizados. Registrar origem e resultado de ações no histórico. |
| Comercial | Conversa → lead → etapa → proposta → ganho/perda | Configurar etapas, responsável e próxima ação. Preservar origem e valor. Conferir conversão com eventos reais. |
| Supervisão | Eventos de atendimento + SLA + CSAT + fluxos | Medir primeira resposta humana, duração, reabertura, resultado, volume e encaminhamento por canal e setor. |
| IA assistida | Conhecimento aprovado → transcrição e evidências → rascunho revisável | Mostrar fontes, mascarar dados aplicáveis, medir uso e permitir edição antes do envio. |
| Cobrança de clientes | Fatura → Pix/boleto → régua → conciliação | Parar lembretes após pagamento, registrar falhas e tratar contatos sem canal autorizado. |
| Webchat | Widget → sessão → caixa de entrada → lead | Manter sessão isolada, aceitar anexos validados e verificar identidade antes de continuar uma conversa. |
| Canais sociais | Instagram, Messenger, Facebook e Telegram → identidade por canal → inbox | Validar evento, deduplicar, exigir revisão de respostas públicas e registrar publicação. |
| Grupos | Provider → grupo → participante → agente → operação vinculada | Conferir suporte por provedor e não misturar histórico entre contextos. |
| Conta e privacidade | 2FA, recuperação, auditoria, exportação e exclusão | Cobrir dois workspaces, recuperação de conta e operações do titular com rastreabilidade. |
| Reputação e mobile | Avaliações → revisão humana → publicação, com inbox responsivo | Cobrir Google Business e Reclame Aqui conforme acesso oficial. Validar transferência e notificações no celular. |

Cadastros de provedores e transmissão real exigem conta de teste autorizada. Fixtures locais usam somente dados sintéticos. Funções específicas de telecomunicações dependem de público e integração contratada.

## Estado da implementação

| Entrega | Disponível na cópia local | Trabalho restante |
| --- | --- | --- |
| Fluxos | Rascunho, simulação, ativação, execução e histórico. Primeiro contato, palavra-chave, horário, coleta, consulta autorizada de serviço, agenda e pagamento. Solicitações podem abrir demandas independentes. O pedido de documento identifica o arquivo esperado e recebe o anexo pelo Webchat verificado, com o protocolo de origem e a demanda preservados. O agendamento oferece horários publicados para o serviço configurado e confirma a reserva no Webchat verificado. Quando há vínculo ERP autorizado, a condição de serviço usa apenas o dado recente recebido daquele serviço. | Conectar e homologar o ERP escolhido e validar a automação no canal autorizado. |
| WhatsApp | Fila compartilhada para texto, mídia, macros, CSAT, cobrança e modelos oficiais posicionais e nomeados. Os modelos nomeados usam o campo aprovado no corpo ou no cabeçalho de texto. O envio manual admite cabeçalho de imagem, vídeo ou PDF e botões compatíveis. Campanhas de texto têm rascunho, revisão, até 20 destinatários por lote, permissão por canal e número, retirada de permissão e status por envio. | Homologar cadastro, modelos nomeados, mídias e botões na Meta. Expandir os formatos de componente conforme necessidade. |
| Contexto | Lead, demanda, cobrança, status de serviço e agenda interna na conversa. A agenda da equipe filtra por período e responsável e abre o protocolo exato. O agendamento interno verifica conflito por responsável. O atendimento admite múltiplas demandas com seleção e vínculos independentes, preservando a demanda principal legada. Administradores e supervisores publicam horários na própria agenda. A reserva mantém o protocolo e a demanda de origem. O painel de serviço recebe observações de um ERP por webhook autenticado e registra fonte e horário no atendimento. | Mapear o payload do ERP escolhido e implementar ações de escrita próprias do fornecedor. |
| Comercial | Kanban configurável, contagem e valor de todos os leads visíveis por etapa, busca por contato, proposta, próxima ação, resultado e motivo de perda. Histórico de etapa e resultado, conversão por etapa de fechamento e origem atribuída pela Meta. Webchat pode abrir lead na etapa configurada. | Validar atribuição de anúncios em homologação. |
| Supervisão | Primeira resposta humana, encerramento, reabertura, CSAT, SLA, transferência, volume por hora, canal e setor, motivos, atribuições, uso de IA, conversão e falhas de webhooks por conector. Horários em Brasília. | Validar leitura dos indicadores com supervisores e cobertura de falhas que só aparecem nos provedores. |
| IA assistida | Ativação por empresa, artigos aprovados, máscara parcial de dados pessoais em texto, rascunho e resumo revisáveis, fontes, tokens e adesão. Transcrição e análise de imagens e PDFs armazenados com ativação explícita e confirmação. Estimativa em USD por chamada quando há preço e medição compatíveis. | Qualidade por caso e validação dos modelos com o provedor. Preço padrão estimado e consumo faturado podem divergir. |
| Cobrança de clientes | Conexão Asaas por workspace, vínculo por CPF/CNPJ, cobranças importadas, Pix, boleto, régua com checagem antes do envio e conciliação em lotes. Relatório mostra valores recebidos por etapa do último lembrete confirmado anterior ao pagamento e explicita registros sem data ou atribuição suficiente. Operador vê falhas por cobrança e pode tentar de novo. O fluxo pode consultar uma cobrança selecionada e autorizada para o destinatário do atendimento, com nova conferência antes do envio. | SMS opcional e teste de ponta a ponta no Asaas de homologação. |
| Webchat | Widget, retomada no navegador, texto e PDF/JPEG/PNG de até 5 MB em ambos os sentidos. E-mail e telefone opcionais com autorização, abertura idempotente e lead. Convite WhatsApp de uso único inicia outro protocolo do mesmo contato. A sessão verificada pode ser transferida por link de uso único de até cinco minutos, com invalidação da sessão anterior. Anexos de pedidos nomeados têm recibo vinculado à demanda, com o arquivo no protocolo Webchat autorizado. | Homologação entre dispositivos físicos, iframe, armazenamento e WhatsApp reais. |
| Canais sociais | Telegram, Messenger e Instagram Direct aceitam texto e mídia conforme o canal. Instagram e Facebook recebem comentários públicos para revisão e publicação confirmada, com reconciliação de resposta incerta pelo identificador exato do provedor. Supervisores podem vincular o histórico de dois canais individuais após confirmação nos dois protocolos selecionados. | Homologar mídias e comentários, validar permissões e inscrição na Meta e no Telegram e avaliar o escopo de formatos restantes. |
| Grupos | Evolution registra remetente e atendente. Protocolos novos ou reconhecíveis usam o identificador exato do grupo. Tarefas usam a mensagem recebida, responsável, prazo, estado, histórico e vínculo explícito à demanda daquela conversa. | Validar nos provedores Evolution autorizados e tratar grupos legados cujo histórico contenha endereços divergentes. Suporte oficial Meta precisa de validação própria. |
| Conta e privacidade | TOTP, recuperação por código descartável, escopo de histórico e arquivos, pedidos de titular com verificação, retenção, exportação e trilha. A retirada de consentimento suspende convites, transferências de Webchat, vínculos de identidade e permissão de campanha. A anonimização suportada elimina permissões e alvos de campanha vinculados. A exportação ZIP inclui anexos com vínculo ao atendimento e inventário de exceções. Em grupos, exporta somente mensagens enviadas pelo número confirmado do titular. A anonimização de anexos elegíveis é persistida e confirmada no armazenamento. Em grupos, o administrador confirma o escopo exato antes de anonimizar mensagens do titular e tarefas vinculadas. A captura em lote usa um snapshot e a restauração isolada reaplica marcadores e verifica arquivos de todos os workspaces num bucket comum. | Configurar o agendamento e a guarda fora do ambiente. Homologar o exercício no MinIO da implantação. Validar sistemas externos, identificadores opacos e anexos externos ou compartilhados. |
| Reputação e mobile | Inbox responsivo, notificações de atribuição e transferência, Google Business oficial, leitura de reclamações pela API oficial do Reclame AQUI e sugestão optativa de resposta com máscara parcial de dados e custo registrado. Reclamações oficiais sem resposta também admitem sugestão revisável. A moderação usa a API do Reclame AQUI e exige confirmação humana. Uma resposta publicada pelo portal só é confirmada no CRM quando o histórico oficial contém uma interação pública inequívoca com o texto aprovado. O pedido de moderação aceita uma evidência de até 1 MB e permite selecionar a empresa de destino pelo nome e ID. | Publicação direta pela API do Reclame AQUI, homologação com licença ativa e teste móvel em dispositivos reais. |

### Decisões operacionais

- O pipeline comercial mantém um lead por conversa. As demandas têm IDs independentes. Uma conversa pode ter uma demanda principal, e cada tarefa de grupo pode ser vinculada a uma demanda específica da conversa. Etapas e resultados do lead são independentes.
- Campanha registra autorização de marketing para número e canal. A fila confirma a autorização, o vínculo e o estado da campanha antes de enviar. O rascunho congela o texto revisado e um modelo alterado exige novo rascunho. O início do lote é explícito. [Política de mensagens WhatsApp](https://whatsappbusiness.com/policy/)
- A captura comercial de webchat guarda os dados de retorno como atributos sem verificação. A tela apresenta os dados de retorno no contexto comercial e a identidade operacional continua vinculada à sessão.
- A migração `202612100001` desativa fluxos legados para que o novo executor só rode após validação e ativação explícita.
- O Telegram usa a URL HTTPS em `CRM_PUBLIC_API_URL`. O assistente utiliza `OPENAI_API_KEY` e a lista opcional `CRM_ASSIST_MODELS`. Chaves de provedores ficam no servidor. 2FA e conexões externas exigem uma chave de criptografia configurada.
- O cadastro do Asaas deste módulo é o da cobrança dos clientes da empresa. Ele não consome as configurações de assinatura do GUTO. A segunda via usa os endpoints oficiais de [consulta](https://docs.asaas.com/reference/recuperar-uma-unica-cobranca) e [Pix](https://docs.asaas.com/reference/obter-qr-code-para-pagamentos-via-pix).
- O Asaas autentica eventos de pagamento com o token secreto. Lembretes saem em modelos utilitários e dependem da autorização registrada para a cobrança e do dono da automação do número. A verificação da cobrança imediatamente antes do envio reduz a janela de corrida com pagamentos. [Autenticação do webhook Asaas](https://docs.asaas.com/docs/receba-eventos-do-asaas-no-seu-endpoint-de-webhook)
- Instagram e Messenger usam o aplicativo configurado em `CRM_META_SOCIAL_APPS` e vínculos autorizados por canal. A resposta privada usa a janela de atendimento e o comentário tem uma confirmação própria. [Mensagens no Messenger](https://developers.facebook.com/docs/messenger-platform/send-messages/)
- A pesquisa de satisfação e o convite de webchat requerem `CRM_PUBLIC_WEB_URL` em HTTPS, conversa oficial, destinatário verificado e janela aberta. O convite vence em até 15 minutos, exige confirmação do provedor antes da abertura e usa o roteador atualizado, que restringe o espelhamento do convite ao CRM. A sessão não carrega mensagens do protocolo anterior.
- A estimativa do assistente considera entrada, saída, cache e duração informada pelo provedor. Chamadas sem medição ou preço ficam sem estimativa. É possível configurar preços no servidor com `CRM_ASSIST_PRICE_USD`. O padrão de rascunho passa a GPT-6 Luna após o desligamento do GPT-5 mini marcado pelo provedor. [Descontinuações](https://developers.openai.com/api/docs/deprecations) · [Preços](https://developers.openai.com/api/docs/pricing)
- O Google exige conta, local e credenciais OAuth autorizados. O conteúdo das avaliações oficiais é lido sob demanda, com referência e fluxo de revisão persistidos. No Reclame Aqui, o operador registra a publicação feita na área oficial da empresa. [Google Business Reviews](https://developers.google.com/my-business/content/review-data) · [Área da empresa no Reclame Aqui](https://manual.reclameaqui.com.br/area-da-empresa)
- A API do Telegram autentica webhooks pelo token secreto do [Bot API](https://core.telegram.org/bots/api#setwebhook). O catálogo de WhatsApp consulta os [modelos da conta WhatsApp Business](https://developers.facebook.com/docs/graph-api/reference/whats-app-business-account/message_templates/). A geração de rascunho usa a [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create).

### Verificação e continuidade

- O mesmo contexto de navegador sintético simulou fluxo, criou lead e demanda, moveu o lead, abriu a conversa em largura de 390 px, carregou os indicadores e enviou um texto no widget. As configurações exibiram o formulário de 2FA e um chat cadastrado. Sem validação em Safari, leitores de tela ou contas de terceiros.
- PostgreSQL descartável e transporte simulado verificam escopo, repetição, cobrança, respostas e migrações. As suítes `test_whatsapp*.py`, `test_crm_commercial.py`, `test_crm_webchat.py` e `test_crm_two_factor.py` devem rodar em processos distintos porque seus fixtures inicializam configurações de banco diferentes. A suíte `backend/tests/test_migration_upgrade.py` verifica banco novo e dois históricos de upgrade.
- Resultado desta rodada local: 33 testes de CRM e roteador, 3 comerciais, 2 de webchat, 4 de 2FA e 3 de migração. Total de 45 aprovados, sem falhas. `tsc --noEmit --incremental false` e `git diff --check` passaram. O detector Impeccable não retornou achados nos arquivos consultados.
- Anscombe mapeou a base, implementou o módulo comercial e avançou a API de webchat. Heisenberg revisou o executor em duas passagens e avançou a implementação de 2FA. Ambos atingiram o limite de uso durante as últimas delegações. A integração e os testes finais foram retomados neste workspace. Uso de tokens por especialista desconhecido.
- Registro de trabalho local `crm-attendance-rollout` no hub, com overlay privado apontando `crm2` para a cópia candidata. A árvore canônica com alterações independentes permanece como referência do cadastro original. Produção e credenciais do concorrente ficaram fora desta implementação.


### Verificação da rodada de 11/12

- Navegador com dados sintéticos. Campanha com prévia, destinatário autorizado, confirmação e estado da fila a 320 e 1280 px. Tarefa de grupo criada, associada a uma demanda e reaberta como concluída a 320 px. Conversão e ocorrências dos conectores renderizadas no relatório a 390 px. O inbox exibiu os dados de retorno do Webchat sob ação explícita, com indicação do estado sem verificação. Modelo com PDF e botão entrou na fila simulada.
- A revisão independente de Kierkegaard encontrou falhas de downgrade, vínculo entre grupo e mensagem, recuperação após erro, atualização após recebimento e paginação. A implementação usa grupo exato, exclusão dos eventos incompatíveis no downgrade, impressão digital do pedido, atualização após commit e paginação por cursor. A revisão inicial não aprova a árvore final.
- Hypatia validou mídia de saída no Webchat. Feynman validou conciliação Asaas. Descartes validou sugestão assistida de reputação. Banach validou captura comercial e migrações. Medições individuais de tokens e tempo de trabalho desconhecidas.
- A homologação ainda deve conferir entrega na Meta e Evolution, arquivos no armazenamento e no iframe do site, cobrança no Asaas, resposta pública no Google e atribuição e transferência em celular. A validação registrada usa dados sintéticos.

- Rodada integrada com 92 testes aprovados em PostgreSQL descartável ou transporte simulado, incluindo três caminhos de migração. Também foi verificada a rejeição de identificadores reservados pelo cadastro genérico, preservando referências externas comuns. TypeScript, ESLint dos componentes modificados e verificação de espaços foram executados localmente.

### Verificação da rodada de 12/12

- 109 testes passaram na rodada integrada com PostgreSQL descartável e transportes simulados. Foram exercitados três caminhos de migração, confirmação em dois canais, resposta repetida e expiração, perda de consentimento, corrida na troca de dispositivo, agenda visível por protocolo, reconciliação de resposta pública e atribuição de pagamentos por etapa. TypeScript, ESLint focado e verificação de espaços passaram.
- No Chrome a 1440 e 390 px, conferi busca por teclado, seleção explícita, geração do código, vínculo pendente, remoção e abertura do protocolo pela agenda. A prévia usa dados fictícios. O teste móvel em dispositivos reais e a homologação dos provedores continuam pendentes.
- Newton implementou e verificou a agenda. Einstein implementou e verificou a troca de dispositivo. A equipe integrou as mudanças de mídia, reconciliação Meta e relatório Asaas em uma única cadeia de migrações. Contadores individuais de tempo e tokens desconhecidos.

### Documentos solicitados no fluxo

- Informe o nome do documento na etapa **Registrar solicitação → Documentos**. A simulação exibe o nome sem criar demanda ou enviar mensagem. A execução registra o pedido e abre uma demanda. O CRM pode usar uma sessão verificada já vinculada ou enviar o convite de um único Webchat elegível. Com mais de um Webchat, a equipe escolhe em **Continuar pelo Webchat**.
- Cada pedido aceita um PDF, PNG ou JPEG de até 5 MB. O visitante seleciona o pedido antes de enviar. O arquivo aparece no protocolo Webchat e o atendimento de origem mostra **Recebido** com acesso ao protocolo do anexo para operadores autorizados. A demanda fica aberta para a revisão da equipe.
- O link de convite tem a validade do fluxo de continuação do Webchat. Um convite expirado pode ser reemitido no mesmo protocolo enquanto o pedido estiver em aberto. A retirada de consentimento suspende pedidos ainda pendentes.

### Autoagendamento no fluxo

- Em **Agenda de serviços → Horários para autoagendamento**, publique o nome do serviço, responsável e período. Em **Registrar solicitação → Agendamento**, informe o mesmo nome. Se o campo ficar vazio, a solicitação segue para a equipe como antes.
- O cliente escolhe e confirma um horário no Webchat verificado. A reserva aparece no protocolo original e na agenda da equipe. Se outro atendimento tomar aquele horário, o Webchat atualiza as opções. Na falta de horários ou de um site inequívoco para o convite, a equipe ainda recebe a demanda.
- A confirmação repetida do mesmo horário retorna a reserva existente. A equipe pode reagendar ou cancelar pela conversa de origem. O Webchat exibe o novo horário ou o cancelamento. Horários consumidos não voltam para a oferta após o cancelamento. Pedidos pendentes expiram em três dias e são revogados se houver retirada de consentimento.
- 121 testes passaram em 17 módulos locais, com PostgreSQL descartável e transportes simulados, incluindo três caminhos de migração. Chrome validou agenda e Webchat em 1440 e 390 px. A homologação em canais reais continua pendente.

### Reclame AQUI pela API oficial

- A empresa é validada na organização HugMe antes da conexão. Administradores e supervisores sincronizam a lista e consultam reclamação, situação, nota e interações públicas. As credenciais são criptografadas e o CRM persiste a referência do ticket. A aprovação interna antecede a publicação no portal e a confirmação manual no CRM.
- 123 testes passaram em 18 módulos, incluindo três cenários de migração. Chrome validou a conexão sintética, a sincronização, a leitura e a recarga do rascunho em 1440 e 390 px.
- Envio público pela API, moderação e homologação com licença ativa permanecem pendentes. [Manual HugMe](https://manual.reclameaqui.com.br/hugme-api)

### Exportação de privacidade com arquivos e grupo

- A exportação administrativa inclui ZIP com arquivos vinculados ao atendimento ou JSON com inventário. Referências ausentes ou sem comprovação ficam identificadas para revisão. Falha temporária mantém o pedido verificado.
- A inclusão em grupo exige confirmar o número do titular e o vínculo com o grupo. Apenas as mensagens recebidas daquele participante em protocolos visíveis entram no pacote. Números ambíguos ficam para revisão.
- Sete testes dirigidos passaram em PostgreSQL descartável. Chrome a 1440 e 390 px validou a seleção de escopo e o arquivo baixado. A retirada de anexos, mensagens coletivas e cópias de backup continua aberta.

### Anonimização de anexos individuais

- A confirmação remove as referências aos anexos elegíveis do atendimento e agenda a remoção física. A solicitação fica em **Remoção de anexos em andamento** até confirmação do armazenamento. A tela mostra o total e falhas acionáveis. Arquivos conhecidos usados por outro atendimento ou resposta rápida exigem revisão antes da remoção.
- O processamento é repetível e conserva uma marca pela referência retirada para recusar novas assinaturas de acesso e reuso. Ele verifica a configuração de versionamento e remove as versões exatas do objeto. Suspensões por permissão ou retenção mantêm a solicitação pendente. [Documentação de versões S3](https://docs.aws.amazon.com/us_en/AmazonS3/latest/userguide/DeletingObjectVersions.html)
- 67 testes dirigidos passaram, incluindo WhatsApp, Webchat e três caminhos de migração. Chrome verificou o fluxo simulado em 1440 e 390 px. A exclusão em backups, mídias externas e mensagens de grupo e a verificação no armazenamento de implantação continuam abertas.


### Anonimização de mensagens em grupos

- A solicitação separada usa um número verificado e único no workspace. A conferência mostra grupos, mensagens, tarefas e anexos. Mudança no escopo exige nova confirmação. O CRM mantém os protocolos coletivos, as conversas individuais e os dados dos demais participantes.
- 129 testes passaram em 18 módulos, incluindo três caminhos de migração. Chrome em 1440 e 390 px verificou o formulário, a confirmação, o histórico e a recarga do protocolo. Um inbox já aberto precisa atualizar para refletir a mudança.
- Identificadores de participante sem vínculo comprovado, cópias externas, eventos brutos e backups continuam pendentes. A remoção física em grupo foi exercitada com armazenamento simulado.


### Situação de serviço por ERP

- Em **Conversa → Serviço e agenda → Situação no ERP**, um administrador vincula o ID do serviço ao atendimento individual. O token é exclusivo daquele vínculo, aparece na criação ou rotação e pode ser revogado. O CRM registra a origem e o horário. A integração é receptiva e não chama o ERP.
- Na condição de fluxo **Serviço está operacional?**, um vínculo autoriza somente o estado correspondente aos dados das últimas 24 horas. Sem observação recente ou permissão, o ramo de contexto indisponível segue para o tratamento configurado. O registro manual permanece separado na ficha.
- Reenvio e atraso não sobrepõem uma observação mais recente. O CRM bloqueia divergência de status para a mesma data, identificador trocado ou token revogado. Retirada de consentimento revoga o vínculo. A exportação inclui a situação e o histórico de mudanças, com o token excluído.
- O contrato é genérico. Ainda é necessário mapear o evento do ERP escolhido, homologar com a empresa e definir ações como executar uma ordem de serviço.

#### Contrato do webhook

O formulário fornece a URL completa e o token na criação, na troca de referência ou na rotação. Configure `Authorization: Bearer <token>` e envie `POST` com JSON. Use o identificador exato do serviço cadastrado e o horário da observação na origem, com fuso.

```json
{
  "external_ref": "OS-DEM-204",
  "status": "operational",
  "observed_at": "2026-12-12T17:00:00-03:00"
}
```

Use `operational`, `degraded`, `unavailable` ou `unknown`. O CRM retorna `204` para observações válidas e reconhece duplicatas e eventos mais antigos sem sobrescrever o último estado. `403` indica autorização inválida. `409` indica referência divergente ou conflito de situação para o mesmo horário. `422` indica dados inválidos.

A prévia local já inclui um vínculo operacional em **Rita Figueiredo**, um dado vencido em **Paulo Nogueira** e um vínculo aguardando atualização em **Júlia Andrade**.


### Moderação e conferência de publicação no Reclame AQUI

- Na ficha importada, administradores e supervisores podem solicitar moderação quando o provedor indicar que a reclamação está elegível. O formulário oferece **Reclamação de outra empresa** e recebe outros códigos conforme a licença. Exige justificativa e confirmação explícita. Para o motivo de outra empresa, o ID de destino é opcional. [Manual da API HugMe](https://manual.reclameaqui.com.br/hugme-api)
- O CRM identifica o pedido no banco antes do envio. Uma resposta incerta fica para consulta, sem reenvio automático. Só há indicação de pedido localizado quando a API retorna um registro novo. A confirmação manual de ausência exige conferência no portal e elegibilidade atual.
- Para publicação pelo portal, **Conferir publicação** compara o texto aprovado ao histórico oficial. Mensagem privada, data anterior à aprovação, texto diferente ou mais de um resultado correspondente ficam pendentes. O histórico de auditoria conserva o ID público da interação confirmada.
- Reclamações oficiais sem resposta podem gerar uma sugestão depois de ocultar os dados pessoais identificáveis no trecho enviado à IA. O operador pode descartar, editar ou salvar o rascunho.
- 26 testes passaram em quatro módulos com PostgreSQL descartável e transporte simulado. Chrome a 1440 e 390 px verificou moderação, atualização após recarga e confirmação da resposta pelo histórico. A publicação direta, anexos de moderação e validação em conta licenciada continuam abertas.


### Evidência e destino no pedido de moderação

- O formulário aceita um arquivo de até 1 MB. O CRM valida tamanho e formato, envia os bytes no campo oficial `file` com nome neutro e registra somente a presença da evidência e a impressão digital do pedido. Reenvio com os mesmos bytes conserva o pedido. Trocar o arquivo para um pedido já reservado dá conflito. O comprovante pode ser removido antes de confirmar. [Manual HugMe](https://manual.reclameaqui.com.br/hugme-api) · [Contrato técnico](https://developer.hugme.com.br/)
- Para **Reclamação de outra empresa**, buscar pelo nome exibe nome e ID e exige selecionar o resultado. Um ID conhecido também pode ser selecionado diretamente. A empresa atual fica fora dos resultados e é recusada como destino.
- 28 testes passaram em quatro módulos, com três cenários de migração. No Chrome a 1440 e 390 px, conferi a seleção entre homônimos, limite de tamanho, correspondência byte a byte no provedor simulado, indicação após recarga, correção do alerta e cancelamento. O transporte Reclame AQUI foi simulado.


### Proteção de privacidade na restauração

- O comando de recuperação captura os marcadores da origem e reaplica as decisões numa cópia isolada. Anonimiza o cadastro individual e as mensagens coletivas identificadas, invalida vínculos revogados e bloqueia arquivos retirados, inclusive chaves antigas ainda presentes no backup.
- A reaplicação roda em uma transação e exige o workspace correto, uma captura recente o suficiente e uma base sem outras conexões. A lista de armazenamento filtra todas as versões de uma chave bloqueada. O procedimento fica no [guia de recuperação](../../deploy/README.md#recuperação-da-privacidade-após-restaurar-um-backup).
- A cópia verifica a identidade dos bloqueios, cobre as chaves locais dos anexos prontos e exige uma versão específica ou SHA-256 de backup. Uma leitura integral do destino confirma os bytes antes de atualizar os vínculos reconhecidos no banco isolado. A retomada aproveita os objetos que ainda correspondem ao backup.
- O exercício usou `pg_dump` e `pg_restore` com PostgreSQL 16 descartável e S3 simulado via HTTP. Cobriu retirada de bloqueio, vínculo com outro workspace, versão antiga selecionada, upload multipart, inventário incompleto, falha parcial com retomada, alteração dos bytes no destino e emissão de URL pelo bucket restaurado.
- `capture-all` grava um manifesto criptografado por workspace da mesma captura. `restore-all` confere todo o conjunto e recupera apenas os workspaces presentes no backup do banco. Os bloqueios, os vínculos de anexos e a auditoria da verificação são aplicados numa transação para todos os workspaces restaurados. O comprovante final é publicado depois do commit.
- O agendamento, a guarda do manifesto fora do backup e a validação no MinIO da implantação ainda precisam ser integrados ao ambiente de operação.

### Contagem e valor no funil comercial

- A consulta do quadro aplica a mesma visibilidade da listagem de leads, inclusive para conversas privadas. Cada etapa soma todos os leads que correspondem ao resultado e ao contato selecionados. O valor é transmitido em centavos como texto para preservar a precisão.
- O quadro carrega 20 cards por etapa e oferece mais cards na própria coluna. Se uma alteração em outra sessão mover um card para antes do cursor e a página acabar antes da contagem prevista, o quadro atualiza os dados. Salvar ou mover um lead também atualiza os totais e volta aos primeiros cards das etapas.
- Sete testes comerciais passaram com PostgreSQL descartável. O novo cenário cobre 205 leads visíveis, duas carteiras, acessos privados, etapas inativas com histórico, valores acima do limite inteiro seguro do JavaScript e nomes buscados fora da primeira página. Chrome a 1440 e 390 px verificou paginação, busca pelo teclado e filtro de resultado. A alteração concorrente e a troca de etapa foram verificadas no desktop. Axe não encontrou violações no cabeçalho e na coluna exercitada.
- Para o aceite com a equipe, abra o funil de um ambiente de homologação com mais de 20 leads numa etapa. Compare o total antes e depois de carregar mais, busque um contato antigo, mova um card e confira o valor nas duas colunas. A atribuição de anúncios continua dependente de um canal Meta de teste.

### Variáveis nomeadas em modelos oficiais do WhatsApp

- Inbox e campanhas preenchem cada variável pelo nome e pela seção do modelo aprovado. A prévia usa os mesmos vínculos do envio. Paginar o catálogo conserva o valor digitado mesmo quando um resultado é retornado em outra ordem. Os modelos posicionais conservam o formato anterior. [Variáveis de modelos na Meta](https://developers.facebook.com/documentation/business-messaging/whatsapp/templates/overview#named-parameters)
- Na régua de cobrança, o operador vincula os três campos do corpo a valor, vencimento e link. O CRM recupera a associação salva e valida o modelo quando coloca o lembrete na fila. Antes do envio, confere de novo os dados da cobrança e cancela o lembrete se o conteúdo tiver mudado.
- A suíte local verificou envio manual, campanha, retirada de permissão e aviso de cobrança com dados sintéticos. A homologação ainda precisa conferir a entrega de modelos nomeados usando um canal de teste da Meta.

### Atualizações dos workers no inbox e nas notificações

- O worker de mídia sinaliza disponibilidade do anexo no commit. As duas rotinas de replay notificam mensagens e estados gravados. Transferências, atribuições e leitura de avisos atualizam o sino de notificações para o destinatário autorizado. Os eventos relatam referências, e a sessão consulta os dados pela API.
- Inbox, notificações e supervisão compartilham a conexão enquanto estiverem na mesma sessão do navegador. Depois de uma reconexão, o inbox recupera a lista e a conversa aberta sem marcar mensagens como lidas outra vez.
- O cenário local usa PostgreSQL, um worker em outro processo e conexões WebSocket reais. A validação na implantação compartilhada e em dispositivos físicos continua pendente.
