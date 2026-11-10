Newsletter IWETI: API de contato e newsletter

Backend em Flask que atende o formulário de contato do site e a lista de newsletter da IWETI.

URL base: https://api.iweti.com
Formato: JSON (Content-Type: application/json) em toda requisição com corpo
Stack: Python + Flask, Gunicorn, Nginx (HTTPS), PostgreSQL (Neon) e envio de emails pela Brevo (SMTP)
Resumo das rotas
Método	Rota	Acesso	O que faz
POST	/contato	Público	Recebe a mensagem do formulário do site e a encaminha para a equipe por email. Opcionalmente cadastra o visitante na newsletter.
POST	/inscrever	Público	Cadastra um email na lista da newsletter.
DELETE	/cancelar-inscricao	Protegida (X-API-Key)	Remove um email da lista.
POST	/enviar-novidade	Protegida (X-API-Key)	Envia um email para todos os inscritos.

Enviar mensagem de contato (pública, usada pelo formulário do site):

curl -X POST https://api.iweti.com/contato -H "Content-Type: application/json" -d "{\"nome\": \"(nome aqui)\", \"email\": \"(email do cliente aqui)\", \"assunto\": \"(assunto aqui, opcional)\", \"mensagem\": \"(mensagem aqui)\", \"recebernovidades\": (true ou false)}"


Cadastrar um email na newsletter (pública):

curl -X POST https://api.iweti.com/inscrever -H "Content-Type: application/json" -d "{\"email\": \"(email para cadastrar aqui)\"}"


Remover um email da newsletter (precisa da senha):

curl -X DELETE https://api.iweti.com/cancelar-inscricao -H "Content-Type: application/json" -H "X-API-Key:(senha aqui)" -d "{\"email\": \"(email para apagar aqui)\"}"


Enviar newsletter pra todos (precisa da senha):

curl -X POST https://api.iweti.com/enviar-novidade -H "Content-Type: application/json" -H "X-API-Key:(senha aqui)" -d "{\"assunto\": \"(assunto aqui)\", \"corpo\": \"(texto do email aqui)\"}"
