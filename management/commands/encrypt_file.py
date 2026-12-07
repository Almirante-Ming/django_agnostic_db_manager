from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from db_portability import encryption as enc


class Command(BaseCommand):
    help = (
        'Encrypt a file (a package, a database dump, anything) with a key derived '
        'from SECRET_KEY. Each file gets its own key; decrypt_file reverses it. '
        'Needs the [encryption] extra. See this app\'s README.md.'
    )

    def add_arguments(self, parser):
        parser.add_argument('path', help='File to encrypt.')
        parser.add_argument('--output', default=None, help='Destination (default: <path>.enc).')
        parser.add_argument('--force', action='store_true', help='Overwrite an existing destination.')
        parser.add_argument(
            '--remove-source', action='store_true',
            help='Delete the plain file after a successful encryption.',
        )

    def handle(self, *args, **options):
        src = Path(options['path'])
        if not src.is_file():
            raise CommandError(f'No such file: {src}')
        dst = Path(options['output']) if options['output'] else src.with_name(src.name + '.enc')
        if dst.exists() and not options['force']:
            raise CommandError(f'{dst} already exists (use --force to overwrite).')
        try:
            enc.encrypt_file(src, dst)
        except enc.EncryptionError as exc:
            raise CommandError(str(exc)) from exc
        if options['remove_source']:
            src.unlink()
        self.stdout.write(str(dst))
