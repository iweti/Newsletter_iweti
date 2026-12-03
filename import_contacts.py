import mailbox
import re
from datetime import timezone
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from uuid import NAMESPACE_URL, uuid5


CONTACT = re.compile(
    r'\ANova mensagem pelo formulário de contato do site\.\n\n'
    r'Nome: (?P<nome>[^\n]+)\nE-mail: (?P<email>[^\n]+)\n'
    r'Assunto: (?P<assunto>[^\n]+)\nAceitou receber novidades: (?P<inscricao>sim|não)'
    r'\n\nMensagem:\n(?P<mensagem>.+)\Z',
    re.DOTALL,
)


def legacy_contact(message, sender, email_valid):
    if parseaddr(str(message.get('From', '')))[1].lower() != sender:
        return None
    if not str(message.get('Subject', '')).startswith('[Site IWETI] '):
        return None
    plain = message.get_body(preferencelist=('plain',))
    if not plain:
        return None
    body = plain.get_content()
    if not isinstance(body, str):
        return None
    fields = CONTACT.fullmatch(body.strip())
    if not fields:
        return None
    email = fields['email'].lower()
    if not email_valid(email) or parseaddr(str(message.get('Reply-To', '')))[1].lower() != email:
        return None
    try:
        date = parsedate_to_datetime(str(message.get('Date', '')))
        date = date if date.tzinfo else date.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    identifier = message.get('Message-ID') or f'{date.isoformat()}:{body}'
    return (
        str(uuid5(NAMESPACE_URL, f'iweti:historico-contato:{identifier}')),
        fields['nome'], email, fields['assunto'], fields['mensagem'], fields['inscricao'] == 'sim', date,
    )


def mbox_contacts(path, sender, email_valid):
    archive = mailbox.mbox(path, factory=lambda file: BytesParser(policy=policy.default).parse(file), create=False)
    try:
        for message in archive:
            yield legacy_contact(message, sender, email_valid)
    finally:
        archive.close()
