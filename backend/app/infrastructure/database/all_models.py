"""
Every SQLAlchemy model in the app must be imported here, exactly once.

Why this file exists: SQLAlchemy resolves string-based relationship
references (e.g. Mapped["Membership"]) against its mapper registry at
configure time. If a model class was never imported anywhere in the
running process, SQLAlchemy can't find it and raises
InvalidRequestError the first time any query touches a relationship
that points at it — even if the two models have nothing to do with
the request being made.

Both app/main.py and migrations/env.py import this module (not the
individual model modules directly) so there is exactly one place to
update when a new module's models are added — forgetting it here is
the failure mode this file exists to prevent.
"""

from app.modules.alumni.models import (  # noqa: F401
    AlumniInterest,
    AlumniProfile,
    AlumniSkill,
    Interest,
    PeerVouch,
    SchoolEmailDomain,
    Skill,
)
from app.modules.audit.models import AuditLogEntry  # noqa: F401
from app.modules.bookings.models import (  # noqa: F401
    Booking,
    BookingAnswer,
    BookingConsent,
    BookingParticipant,
    EventMessage,
    Ticket,
)
from app.modules.connections.models import Connection  # noqa: F401
from app.modules.domain_events.models import DomainEvent  # noqa: F401
from app.modules.events.models import (  # noqa: F401
    Event,
    EventConsent,
    EventQuestion,
    EventSeries,
    EventSlot,
)
from app.modules.files.models import File  # noqa: F401
from app.modules.identity.models import Session, User  # noqa: F401
from app.modules.memberships.models import Membership  # noqa: F401
from app.modules.messaging.models import (  # noqa: F401
    Conversation,
    ConversationMember,
    Message,
)
from app.modules.moderation.models import Report  # noqa: F401
from app.modules.organizations.models import Organization  # noqa: F401
from app.modules.payments.models import PaymentAccount  # noqa: F401
from app.modules.push.models import PushSubscription  # noqa: F401
from app.modules.work_log.models import WorkLogEntry  # noqa: F401
