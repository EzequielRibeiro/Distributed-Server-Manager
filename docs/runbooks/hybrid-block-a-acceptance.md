# Homologação privada do helper Hybrid

Use uma VM Linux descartável com systemd como PID 1, cgroups funcionais, Polkit,
espaço para dois backups e um snapshot inicial. Use uma instância Minecraft de
teste com dados sintéticos. Mantenha a VM isolada de Horizon, VPS e credenciais
de produção. Registre a distribuição, versão do systemd e SHA do código.

## Admissão do pacote

1. Prepare o pacote pelo pipeline oficial de candidata privada. A entrada
   aprovada na allowlist deve vincular commit e árvore de origem ao commit e
   árvore de empacotamento. Mantenha `release_authorized=false` e
   `publish_release=false`.
2. Guarde o ID da execução, o ID do artefato criptografado e o manifesto.
   Confira a proveniência, a assinatura com a chave pública oficial e os
   SHA-256 do manifesto e dos pacotes antes de instalar na VM.
3. Após a instalação, compare o digest do materializador e das suas
   dependências com o manifesto. Registre `systemctl cat dsm-hybrid-agent-materialize@.service`
   e confirme as restrições da unit instalada. Execute o helper mediante o
   Agent e a admissão Polkit existente, usando a identidade instalada.

## Ensaio e evidências

- Crie um backup por meio do Agent com a instância em modo Hybrid. Confirme
  a custódia privada 0710, a exclusão mútua com o contrato protected-v1 e a
  correspondência de ID, tamanho e SHA-256. Restaure em uma instância descartável
  e compare o conteúdo com a origem.
- Faça uma migração Minecraft de teste. Colete os estados de provisionamento
  e operação, a identidade da transação, o checksum do journal, o comprovante
  final e o trecho do journal da unit. Confirme que backup, journal e
  comprovante permanecem após a remoção do rollback e do staging.
- Interrompa após conclusão durável e antes da remoção. Repita também durante
  a remoção. Confirme que a retomada conclui a limpeza sem nova parada do jogo.
  Force uma falha anterior à conclusão para demonstrar que o rollback continua
  disponível e é restaurável.
- Como usuário do serviço, tente introduzir um diretório com nome reservado,
  substituir uma árvore e reapresentar o comprovante de outra transação.
  Verifique que a classificação permanece operacional ou que o inventário
  retorna indisponível, e que a limpeza recusa a árvore divergente.
- Compare cota operacional e categorias de staging, recuperação e backup no
  Agent e no painel. Confira também no histórico a confirmação auditada do
  ator e alvo para uma operação de risco.

Anexe os IDs, hashes, saídas e estados redigidos à evidência da PR #1181.
A homologação depende de um pacote privado assinado para o SHA em revisão e de
uma VM com systemd funcional. O resultado da CI registra a validação de
desenvolvimento.

## Custódia do pool privado

Na ativação do helper autenticado, a instalação deve proteger o ancestral
runtime/ com proprietário root, grupo do serviço e sticky bit (1775).
A conta do serviço continua criando e renomeando suas próprias entradas,
mas não pode renomear o pool filho pertencente ao root. O helper recusa
ancestrais não pertencentes ao root ou graváveis sem sticky bit e exige
pool não gravável por terceiros. Confirmar essa propriedade no pacote
instalado, inclusive após atualização e rollback, sem chown recursivo.
