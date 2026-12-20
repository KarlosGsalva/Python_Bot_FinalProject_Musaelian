import subprocess
import sys
from textwrap import dedent


def test_notification_import_is_isolated() -> None:
    probe = dedent(
        """
        import sys

        import notification
        import notification.delivery
        import notification.delivery.application
        import notification.delivery.application.acceptance
        import notification.delivery.application.ports
        import notification.delivery.application.worker
        import notification.delivery.application.worker_outcomes
        import notification.delivery.application.worker_ports
        import notification.delivery.domain
        import notification.delivery.domain.attempt
        import notification.delivery.domain.lifecycle
        import notification.delivery.domain.classification
        import notification.delivery.domain.decisions
        import notification.delivery.domain.policy
        import notification.delivery.domain.state
        import notification.delivery.domain.values

        assert notification.__file__ is not None
        imported = {name.partition(".")[0] for name in sys.modules}
        unexpected = imported - sys.stdlib_module_names - {"notification", "__main__"}
        assert not unexpected, unexpected
        """
    )
    subprocess.run([sys.executable, "-I", "-B", "-c", probe], check=True)
