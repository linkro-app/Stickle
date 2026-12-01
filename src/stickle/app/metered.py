"""Whether this computer's connection is metered (paid for by the amount, as a
phone's shared connection often is), as its system tells: Windows by the
connection's cost, Linux by NetworkManager, macOS by Low Data Mode — through
Qt's network information, whose plugins ship with the app."""

import logging

from PySide6.QtCore import QCoreApplication, QObject, Signal

log = logging.getLogger(__name__)


class Metered(QObject):
    """Told by the system from the time it is made, and as that changes."""

    changed = Signal()

    def __init__(self, parent: QObject | None = None, system: bool = True) -> None:
        """system: told by the system (else only as told by hand, in tests)."""
        super().__init__(parent)
        self.known = False  # whether the system tells at all
        self.metered = False
        if system:
            self._follow_the_system()

    def _follow_the_system(self) -> None:
        # Loaded only once sync is on: no plugin for a computer that does not sync.
        from PySide6.QtNetwork import QNetworkInformation

        feature = QNetworkInformation.Feature.Metered
        if not QNetworkInformation.loadBackendByFeatures(feature):
            log.info("metered connections: this system does not tell")
            return
        information = QNetworkInformation.instance()  # loaded: there is one
        if not information.supports(feature):
            log.info("metered connections: this system does not tell")
            return
        log.info("metered connections: told by %s", information.backendName())
        information.isMeteredChanged.connect(self.tell)
        self.tell(information.isMetered())

    def tell(self, metered: bool) -> None:
        """As the system says it is now."""
        if self.known and metered == self.metered:
            return
        self.known = True
        if metered != self.metered:
            log.info("metered connection: %s", "yes" if metered else "no")
        self.metered = metered
        self.changed.emit()


SYSTEM = True  # what is made is told by the system (tests: by hand)
_shared: Metered | None = None


def shared() -> Metered:
    """The app's, made as sync first needs it (from then on, for every
    connection the app makes)."""
    global _shared
    if _shared is None:
        _shared = Metered(QCoreApplication.instance(), system=SYSTEM)
    return _shared
