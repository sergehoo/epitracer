"""Worker Celery : compatibilité kombu/redis-py et journaux visibles.

Constat (18/11 → 30/11/2026) : après reconstruction de l'image, kombu 5.7
(non figé) exigeait redis-py ≥ 6.1 alors que redis 5.2 est figé. Le worker
s'arrêtait à chaque démarrage (20 000+ redémarrages) sans afficher l'erreur :
plus aucun rapport, relance ni rappel n'était exécuté.
"""
from __future__ import annotations

from types import SimpleNamespace

from django.conf import settings


def test_kombu_redis_transport_accepts_the_installed_redis_client():
    from kombu.transport import redis as kombu_redis

    # Lève VersionMismatch si kombu et redis-py sont incompatibles.
    client = kombu_redis.Channel._get_client(SimpleNamespace(global_keyprefix=""))
    assert client is not None


def test_celery_keeps_django_logging_so_worker_errors_are_visible():
    assert settings.CELERY_WORKER_HIJACK_ROOT_LOGGER is False
    assert settings.LOGGING["loggers"]["celery"]["handlers"] == ["console"]
