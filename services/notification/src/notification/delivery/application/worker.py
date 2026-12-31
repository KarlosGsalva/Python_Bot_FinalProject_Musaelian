"""Three-phase crash-safe delivery worker use case."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from inspect import iscoroutinefunction
from typing import cast

from notification.delivery.application import ports
from notification.delivery.application import worker_outcomes as wo
from notification.delivery.application import worker_ports as wp
from notification.delivery.domain import classification as cl
from notification.delivery.domain import decisions
from notification.delivery.domain import values as v
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.domain.return_outcomes import derive_attempt_return_outcome
from notification.delivery.domain.values import DeliveryOutcome as Outcome

_INVALID_REVAL = wp.RevalidationUnavailable(
    cl.RevalidationFailure.INVALID_RESPONSE.classify()
)
_UNREADABLE_SEND = wp.TelegramSendFailed(
    cl.TelegramFailure.UNREADABLE_RESPONSE.classify()
)
_K = wo.WorkerOutcomeKind
_Result = wo.ProcessDeliveryResult
_UoW = ports.NotificationDeliveryUnitOfWork


async def _persist(
    uow: _UoW,
    result: _Result,
    *prior: Job,
    repository: ports.ReturnOutcomeIntentRepository | None = None,
) -> _Result:
    for step in (*prior, result.job):
        await uow.jobs.save(step)
    if result.return_outcome is not None:
        assert repository is not None
        await repository.add(result.return_outcome)
    await uow.commit()
    return result


_DELIVERY_FIELDS = (
    "intent status attempts next_attempt_at consecutive_revalidation_deferrals "
    "deferral_until suppressed_at terminated_at acceptance_evidence"
).split()


def _same_delivery_state(a: Job, b: Job) -> bool:
    """Compare delivery progression while tolerating an independent broker ack."""
    return all(getattr(a, name) == getattr(b, name) for name in _DELIVERY_FIELDS)


@dataclass(frozen=True, slots=True)
class NotificationDeliveryWorkerService:
    uow_factory: Callable[[], _UoW]
    revalidator: wp.DeliveryRevalidator
    transport: wp.TelegramDeliveryTransport
    clock: Callable[[], datetime] = field(kw_only=True)
    attempt_id_factory: Callable[[], v.DeliveryAttemptId] = field(kw_only=True)

    return_outcome_policy: wp.ReturnOutcomePolicy = field(
        default_factory=wp.DefaultReturnOutcomePolicy, kw_only=True
    )
    outcome_event_id_factory: Callable[[], v.ReturnOutcomeEventId] | None = field(
        default=None, kw_only=True
    )

    def __post_init__(self) -> None:
        reval = getattr(self.revalidator, "revalidate", None)
        send = getattr(self.transport, "send", None)
        deps = (self.uow_factory, self.clock, self.attempt_id_factory, reval, send)
        v.require(all(callable(d) for d in deps))
        v.require(
            callable(
                getattr(self.return_outcome_policy, "requires_return_outcome", None)
            )
        )
        v.require(
            self.outcome_event_id_factory is None
            or callable(self.outcome_event_id_factory)
        )

    def _requires_return_outcome(self, intent: v.LogicalNotificationIntent) -> bool:
        decision = self.return_outcome_policy.requires_return_outcome(intent)
        if type(decision) is not bool:
            raise ports.ReturnOutcomePortUnavailableError(
                "Return-outcome policy must return a boolean"
            )
        return decision

    def _require_return_outcome_capability(
        self, uow: _UoW
    ) -> ports.ReturnOutcomeIntentRepository:
        if self.outcome_event_id_factory is None:
            raise ports.ReturnOutcomePortUnavailableError(
                "Return-outcome ID factory required"
            )
        repo = getattr(uow, "return_outcomes", None)
        if not iscoroutinefunction(getattr(repo, "add", None)):
            raise ports.ReturnOutcomePortUnavailableError(
                "Async return-outcome repository required"
            )
        return cast(ports.ReturnOutcomeIntentRepository, repo)

    async def process_job(self, job_id: v.NotificationJobId) -> _Result:
        v.require_type(job_id, v.NotificationJobId)
        preflight = await self._preflight(job_id)
        if isinstance(preflight, _Result):
            return preflight
        job, required = preflight
        revalidation = await self._revalidate(job)
        claimed = await self._apply_revalidation(job, revalidation, required)
        if isinstance(claimed, _Result):
            return claimed
        in_progress, request = claimed
        return await self._record_outcome(
            in_progress, await self._send(in_progress, request), required
        )

    async def _preflight(
        self, job_id: v.NotificationJobId
    ) -> tuple[Job, bool] | _Result:
        async with self.uow_factory() as uow:
            job = await self._load(uow, job_id)
            if job.is_terminal:
                return _Result(_K.ALREADY_TERMINAL, job)
            if job.status is Outcome.IN_PROGRESS:
                return _Result(_K.ALREADY_IN_PROGRESS, job)
            now = v.utc(self.clock())
            if job.requires_retry_policy_decision and job.next_attempt_at is None:
                return await _persist(uow, wo.settle_retry(job, now))
            d = decisions.dispatch(job, now)
            if isinstance(d, decisions.DispatchAuthorization):
                required = self._requires_return_outcome(job.intent)
                if required:
                    self._require_return_outcome_capability(uow)
                return job, required
            if d.not_due_yet:
                return _Result(_K.NOT_DUE_YET, job, next_attempt_at=job.next_attempt_at)
            return await _persist(uow, wo.terminate_job(job, now, d))

    async def _revalidate(self, job: Job) -> wp.RevalidationResult:
        req = wp.RevalidationRequest.from_intent(job.intent)
        try:
            raw: object = await self.revalidator.revalidate(req)
        except Exception:
            return _INVALID_REVAL
        if isinstance(raw, wp.RevalidationApproved) and raw.matches_request(req):
            return raw
        if isinstance(raw, (wp.RevalidationDenied, wp.RevalidationUnavailable)):
            return raw
        return _INVALID_REVAL

    async def _apply_revalidation(
        self, preflight: Job, reval: wp.RevalidationResult, required: bool
    ) -> tuple[Job, wp.TelegramSendRequest] | _Result:
        async with self.uow_factory() as uow:
            cur = await self._load(uow, preflight.job_id, preflight)
            now = self._now(cur)
            if isinstance(reval, wp.RevalidationDenied):
                sup = cur.suppress(suppressed_at=now, reason_code=reval.reason_code)
                return await _persist(uow, _Result(_K.SUPPRESSED, sup))
            if isinstance(reval, wp.RevalidationUnavailable):
                res = wo.settle_revalidation(cur, now, reval.failure)
                return res if res.kind is _K.NOT_DUE_YET else await _persist(uow, res)
            auth = decisions.dispatch(cur, now)
            if isinstance(auth, decisions.Decision):
                if auth.not_due_yet:
                    return _Result(_K.NOT_DUE_YET, cur, None, cur.next_attempt_at)
                return await _persist(uow, wo.terminate_job(cur, now, auth))
            if required:
                self._require_return_outcome_capability(uow)
            active = self._start(cur, reval.destination_id, now, auth)
            await uow.jobs.save(active)
            await uow.commit()
            return active, wp.TelegramSendRequest.from_active_job(active, reval.context)

    async def _send(
        self, in_progress: Job, request: wp.TelegramSendRequest
    ) -> wp.TelegramSendResult:
        try:
            raw: object = await self.transport.send(request)
        except Exception:
            return _UNREADABLE_SEND
        started = in_progress.attempts[-1].started_at
        if isinstance(raw, wp.TelegramSendAccepted) and raw.acknowledged_at >= started:
            return raw
        if isinstance(raw, wp.TelegramSendFailed):
            return raw
        return _UNREADABLE_SEND

    async def _record_outcome(
        self, in_progress: Job, outcome: wp.TelegramSendResult, required: bool
    ) -> _Result:
        async with self.uow_factory() as uow:
            cur = await self._load(uow, in_progress.job_id, in_progress)
            repository = (
                self._require_return_outcome_capability(uow) if required else None
            )
            prior, result = self._settle(cur, outcome)
            if required:
                assert (
                    self.outcome_event_id_factory is not None
                    and result.attempt is not None
                )
                fact = derive_attempt_return_outcome(
                    result.job, result.attempt, self.outcome_event_id_factory()
                )
                result = replace(result, return_outcome=fact)
            return await _persist(uow, result, *prior, repository=repository)

    def _settle(
        self, cur: Job, outcome: wp.TelegramSendResult
    ) -> tuple[tuple[Job, ...], _Result]:
        att = cur.attempts[-1]
        if isinstance(outcome, wp.TelegramSendAccepted):
            ack = cur.record_telegram_acknowledgement(
                att.attempt_id,
                telegram_message_id=outcome.telegram_message_id,
                acknowledged_at=outcome.acknowledged_at,
            )
            return (), _Result(_K.ACKNOWLEDGED, ack, ack.attempts[-1])
        observed = v.at_or_after(self.clock(), att.started_at)
        decision_at = max(observed, v.utc(cur.updated_at))
        steps, result = wo.settle_send_failure(
            cur, att.attempt_id, outcome.failure, observed, decision_at
        )
        return steps[:-1], result

    def _start(
        self,
        cur: Job,
        dest: v.TelegramDestinationId,
        now: datetime,
        auth: decisions.DispatchAuthorization,
    ) -> Job:
        att_id = self.attempt_id_factory()
        v.require_type(att_id, v.DeliveryAttemptId)
        if cur.allows_initial_attempt:
            return cur.start_attempt(att_id, destination_id=dest, started_at=now)
        return cur.start_retry_attempt(
            att_id, destination_id=dest, started_at=now, authorization=auth
        )

    def _now(self, cur: Job) -> datetime:
        return max(v.at_or_after(self.clock(), cur.accepted_at), v.utc(cur.updated_at))

    async def _load(
        self, uow: _UoW, job_id: v.NotificationJobId, expected: Job | None = None
    ) -> Job:
        job = await uow.jobs.get_by_id(job_id)
        if job is None:
            raise ports.NotificationJobNotFoundError("Delivery job not found")
        if expected is not None and not _same_delivery_state(expected, job):
            raise ports.ConcurrentNotificationUpdateError("Stale delivery claim")
        return job
