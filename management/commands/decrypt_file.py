from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from db_portability import encryption as enc


class Command(BaseCommand):
    help = (
        'Decrypt a file produced by encrypt_file (or extract_database --encrypt). '
        'Tries SECRET_KEY, then SECRET_KEY_FALLBACKS. Writes nothing if the file '
        'is damaged or its key is not configured.'
    )

    def add_arguments(self, parser):
        parser.add_argument('path', help='Encrypted file.')
        parser.add_argument(
            '--output', default=None,
            help='Destination (default: <path> without .enc, or <path>.dec).',
        )
        parser.add_argument('--force', action='store_true', help='Overwrite an existing destination.')

    def handle(self, *args, **options):
        src = Path(options['path'])
        if not src.is_file():
            raise CommandError(f'No such file: {src}')
        if options['output']:
            dst = Path(options['output'])
        elif src.suffix == '.enc':
            dst = src.with_suffix('')
        else:
            dst = src.with_name(src.name + '.dec')
        if dst.exists() and not options['force']:
            raise CommandError(f'{dst} already exists (use --force to overwrite).')
        try:
            enc.decrypt_file(src, dst)
        except enc.EncryptionError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(str(dst))
