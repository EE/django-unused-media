import logging
import os
import re
import time

from django.apps import apps
from django.conf import settings
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand
from django.db import models

logger = logging.getLogger(__name__)


class Command(BaseCommand):

    help = "Clean unused media files which have no reference in models"

    def add_arguments(self, parser):

        parser.add_argument('--noinput', '--no-input',
                            dest='interactive',
                            action='store_false',
                            default=True,
                            help='Do not ask confirmation')

        parser.add_argument('-e', '--exclude',
                            dest='exclude',
                            action='append',
                            default=[],
                            help='Exclude files by mask (only * is supported), can use multiple --exclude')

        parser.add_argument('--minimum-file-age',
                            dest='minimum_file_age',
                            default=24 * 60 * 60,
                            type=int,
                            help='Skip files younger than this age (sec), a day by default')

        parser.add_argument('--remove-empty-dirs',
                            dest='remove_empty_dirs',
                            action='store_true',
                            default=False,
                            help='Remove empty dirs after files cleanup')

        parser.add_argument('-n', '--dry-run',
                            dest='dry_run',
                            action='store_true',
                            default=False,
                            help='Dry run without any affect on your data')

    def handle(self, *args, **options):
        self.verbosity = options['verbosity']

        unused_media = get_unused_media(
            exclude=options['exclude'],
            minimum_file_age=options['minimum_file_age'],
        )

        if not unused_media:
            self._report('Nothing to delete. Exit')
            return

        self._report('Files to remove:\n' + '\n'.join(sorted(unused_media)), verbosity=2)
        self._report('Total files will be removed: {}'.format(len(unused_media)))

        if options['dry_run']:
            self._report('Dry run. Exit.')
            return

        if options['interactive']:
            question = 'Are you sure you want to remove {} unused files? (y/N)'.format(len(unused_media))
            if input(question).upper() != 'Y':
                self._report('Interrupted by user. Exit.')
                return

        remove_media(unused_media)

        if options['remove_empty_dirs']:
            remove_empty_dirs()

        self._report('Done. Total files removed: {}'.format(len(unused_media)))

    def _report(self, message, verbosity=1):
        if self.verbosity >= verbosity:
            self.stdout.write(message)


def get_used_media():
    """
        Get media which are still used in models
    """

    media = set()

    fields = get_file_fields()

    logger.info("Starting to scan %d fields for media references", len(fields))

    for field in fields:
        field_refs = list(
            field.model._base_manager
            .exclude(**{field.name: ''}).exclude(**{'%s__isnull' % field.name: True})
            .values_list(field.name, flat=True)
        )
        media.update(field_refs)

        logger.info(
            "Scanning %s.%s.%s... got %d media refs, %d unique media refs so far",
            field.model._meta.app_label, field.model._meta.model_name,
            field.name, len(field_refs), len(media),
        )

    logger.info("Finished scanning. Found %d unique media references", len(media))

    return media


def get_all_media():
    """
        Get every file in storage with its modification timestamp
    """

    media = {}

    logger.info("Starting to scan media storage for files")

    for name, modified_at in _list_media(default_storage):
        media[name] = modified_at.timestamp()
        if len(media) % REPORT_EVERY_N_FILES == 0:
            logger.info("Listed %d files so far", len(media))

    logger.info("Finished scanning storage. Found %d files", len(media))

    return media


REPORT_EVERY_N_FILES = 1000


def _list_media(storage):
    """
        Yield the name and modification time of every file in storage
    """
    # Django's Storage API lists names alone, which leaves a request per file to learn its age.
    # A storage that lists the dates in bulk offers list_all_modified_times() instead.
    list_all_modified_times = getattr(storage, 'list_all_modified_times', None)
    if list_all_modified_times:
        return list_all_modified_times()
    return _list_directory(storage, '')


def _list_directory(storage, prefix):
    directories, files = storage.listdir(prefix)
    for name in files:
        yield prefix + name, storage.get_modified_time(prefix + name)
    for directory in directories:
        yield from _list_directory(storage, prefix + directory + '/')


def _exclusion(patterns):
    """
        A test of whether a name, or a directory above it ('a/', 'a/b/'), matches a pattern where * is any text
    """
    compiled = [re.compile(r'^%s$' % re.escape(pattern).replace('\\*', '.*')) for pattern in patterns]

    def excluded(name):
        parts = name.split('/')
        paths = ['/'.join(parts[:depth]) + '/' for depth in range(1, len(parts))] + [name]
        return any(pattern.match(path) for pattern in compiled for path in paths)

    return excluded


def get_unused_media(exclude=(), minimum_file_age=0):
    """
        Get media which are not used in models
    """

    # A file uploaded just before the references are read may belong to a row
    # whose transaction has not committed yet,
    # so a file counts as old only if it was old enough before the scan started.
    old_until = time.time() - minimum_file_age
    all_media = get_all_media()
    used_media = get_used_media()
    excluded = _exclusion(exclude)

    unreferenced = {
        name: modified_at for name, modified_at in all_media.items()
        if name not in used_media and not excluded(name)
    }
    unused = {name for name, modified_at in unreferenced.items() if modified_at <= old_until}

    logger.info(
        "Analysis complete: %d total files, %d used files, %d unused files, %d missing files, "
        "%d more unused files younger than %d s left alone",
        len(all_media), len(used_media), len(unused), len(used_media - all_media.keys()),
        len(unreferenced) - len(unused), minimum_file_age,
    )

    return unused


def remove_media(files):
    """
        Delete file from media dir
    """
    for filename in files:
        logger.info('Removing %s', filename)
        default_storage.delete(filename)


def remove_empty_dirs(path=None):
    """
        Recursively delete empty directories; return True if everything was deleted.
    """

    if not path:
        path = settings.MEDIA_ROOT

    if not os.path.isdir(path):
        return False

    listdir = [os.path.join(path, filename) for filename in os.listdir(path)]

    if all(list(map(remove_empty_dirs, listdir))):
        logger.info('Removing empty dir %s', path)
        os.rmdir(path)
        return True
    else:
        return False


def get_file_fields():
    """
        Get all fields which are inherited from FileField
    """

    # get models
    all_models = apps.get_models()

    # get fields
    fields = []

    for model in all_models:
        for field in model._meta.get_fields():
            if isinstance(field, models.FileField):
                fields.append(field)

    logger.info("Detected %d model fields that inherit from FileField", len(fields))

    return fields
