@preconcurrency import ApplicationServices
import CoreGraphics
import Darwin
import Foundation

// The wire deadline is boot-relative and includes system sleep. Do not compare it with
// systemUptime/mach_absolute_time, or restart a relative two-minute interval here.
enum ForegroundLoanClock {
    static func now() -> TimeInterval {
        Double(clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW)) / 1_000_000_000
    }

    static func schedule(_ deadline: TimeInterval, _ fire: @escaping () -> Void) -> () -> Void {
        let task = Task.detached(priority: .userInitiated) {
            let clock = ContinuousClock()
            while !Task.isCancelled {
                let anchor = clock.now
                let remaining = deadline - now()
                if remaining <= 0 {
                    // Cleanup can wait for an in-flight OS call; do not block a Swift executor.
                    DispatchQueue.global(qos: .userInitiated).async { fire() }
                    return
                }
                // Anchor before sampling RAW: suspend/preemption here must not extend the loan.
                do { try await clock.sleep(until: anchor.advanced(by: .seconds(remaining)), tolerance: .zero) }
                catch { return }
            }
        }
        return { task.cancel() }
    }
}

struct TakeoverToken: Equatable {
    let ref: String
}

struct ForegroundFocusConsent: Equatable {
    let decidedAtContinuousUS: Int
    let frontmostPID: pid_t

    func remainedQuiet(idle: TimeInterval?, checkedAt now: TimeInterval) -> Bool {
        guard (1..<9_007_199_254_740_992).contains(decidedAtContinuousUS), frontmostPID > 0,
              now.isFinite, let idle, idle.isFinite, idle > 0, idle <= now else { return false }
        let decision = Double(decidedAtContinuousUS) / 1_000_000
        // Round the elapsed interval conservatively: a tie or an uncertain sample is not proof.
        return decision <= now && idle > now - decision.nextDown
    }
}

enum TakeoverError: Error, Equatable {
    case stalePlan
    case alreadyConsumed
    case authorityMismatch
    case targetChanged
    case targetNotFrontmost
    case coveredByFocusedModal
    case activityUnavailable
    case userActivityPaused
    case loanExpired
    case sidecarFailed
    case cleanupFailed
}

struct ForegroundTakeoverPlanAuthority {
    let target: WindowTarget
    let guardValue: ActionGuard
    // Immutable observation authority; planning may enrich the execution focus.
    let snapshotGuard: ActionGuard
    let plan: DispatchPlan
    let actions: [NativeAction]
    let application: PIDTargetApplication
    let dispatcher: InputDispatcher?
    let fragmentRequest: ForegroundFragmentPlanRequest?

    init(
        target: WindowTarget,
        guardValue: ActionGuard,
        plan: DispatchPlan,
        actions: [NativeAction],
        application: PIDTargetApplication,
        dispatcher: InputDispatcher? = nil,
        fragmentRequest: ForegroundFragmentPlanRequest? = nil,
        snapshotGuard: ActionGuard? = nil
    ) {
        self.target = target
        self.guardValue = guardValue
        self.snapshotGuard = snapshotGuard ?? guardValue
        self.plan = plan
        self.actions = actions
        self.application = application
        self.dispatcher = dispatcher
        self.fragmentRequest = fragmentRequest
    }
}

struct ForegroundTakeoverExecutionAuthority {
    let planAuthority: ForegroundTakeoverPlanAuthority
    let lease: UserActivitySessionLease
    let popupPointerPoint: CGPoint?
    let loanDeadline: TimeInterval?
}

final class ForegroundTakeoverCoordinator {
    typealias PlanConsumer = (String) -> ForegroundTakeoverPlanAuthority?
    typealias LoanAlarm = (_ deadline: TimeInterval, _ fire: @escaping () -> Void) -> () -> Void

    // Takeover evidence is something the person starts: a key or button press, the wheel, motion or a
    // drag. A key, button or modifier release only ends a gesture that began earlier, such as the key that
    // answered a terminal approval on press. The activity monitor ignores the same releases.
    static let physicalPressEventTypes: [CGEventType] = [.keyDown, .leftMouseDown, .rightMouseDown, .otherMouseDown,
                                                         .scrollWheel, .mouseMoved, .leftMouseDragged,
                                                         .rightMouseDragged, .otherMouseDragged]

    // Sample counts, never key values. Equality can only keep an existing loan valid.
    static func physicalInputCounts() -> [UInt32] {
        physicalInputCounts { CGEventSource.counterForEventType(.hidSystemState, eventType: $0) }
    }

    static func physicalInputCounts(counter: (CGEventType) -> UInt32) -> [UInt32] {
        physicalPressEventTypes.map(counter)
    }

    static func secondsSincePhysicalInput() -> TimeInterval? {
        secondsSincePhysicalInput { CGEventSource.secondsSinceLastEventType(.hidSystemState, eventType: $0) }
    }

    /// The most recent press of any class above. One unusable sample makes the answer unknown.
    static func secondsSincePhysicalInput(since: (CGEventType) -> TimeInterval) -> TimeInterval? {
        var newest: TimeInterval?
        for type in physicalPressEventTypes {
            let seconds = since(type)
            guard seconds.isFinite, seconds >= 0 else { return nil }
            newest = min(newest ?? seconds, seconds)
        }
        return newest
    }

    private struct ReleaseCheckpoint {
        let loanDeadline: TimeInterval
        let target: WindowTarget
        let previousPID: pid_t
        let counts: [UInt32]
    }

    // Only compensates a cancelled acknowledgement of end(false). No plan, window content,
    // lease, cursor or capability to deliver input survives the end of the presentation.
    private struct PresentationReceipt {
        let ref: String
        let expires: TimeInterval
        let targetPID: pid_t
        let previousPID: pid_t?
        let counts: [UInt32]
        var pendingProof: UUID? = nil
    }

    private final class Record {
        var authority: ForegroundTakeoverPlanAuthority
        var popupPointerPoint: CGPoint?
        let lease: UserActivitySessionLease
        let oldFrontmostPID: pid_t?
        let fragmentAuthority: ForegroundFragmentAuthority?
        let restorePreviousFocus: Bool
        let loanDeadline: TimeInterval?
        let loanOrigin: WindowTarget?
        var expiryTimer: DispatchSourceTimer?
        var cancelLoanExpiry: (() -> Void)?
        var actConsumed = false
        var releaseCounts: [UInt32] = []
        var releaseInterrupted = true
        var consumedOneShot: Bool { actConsumed && loanDeadline == nil && fragmentAuthority == nil }
        var completedOrdinaryAct = false
        var presentationProbe: UUID?
        var cleanupOutcome: TakeoverOutcome?
        var cleanupInProgress = false
        var terminalClaimed = false
        var commitInProgress = false
        var terminationPending = false

        init(
            authority: ForegroundTakeoverPlanAuthority,
            lease: UserActivitySessionLease,
            popupPointerPoint: CGPoint? = nil,
            oldFrontmostPID: pid_t?,
            fragmentAuthority: ForegroundFragmentAuthority? = nil,
            restorePreviousFocus: Bool = true,
            loanDeadline: TimeInterval? = nil,
            loanOrigin: WindowTarget? = nil
        ) {
            self.authority = authority
            self.popupPointerPoint = popupPointerPoint
            self.lease = lease
            self.oldFrontmostPID = oldFrontmostPID
            self.fragmentAuthority = fragmentAuthority
            self.restorePreviousFocus = restorePreviousFocus
            self.loanDeadline = loanDeadline
            self.loanOrigin = loanOrigin
        }
    }

    private let activity: any UserActivityMonitoring
    private let activation: any ApplicationActivationControlling
    private let cursor: any VirtualCursorPresenting
    let frontmostPID: () -> pid_t?
    private let applicationExists: (pid_t) -> Bool
    private let inputCounts: () -> [UInt32]
    private let physicalIdleSeconds: () -> TimeInterval?
    private let presentationWindowMatches: (WindowTarget) -> Bool
    private let attachedLoanSheetMatches: (WindowTarget, WindowTarget) -> Bool
    private let traceWindowPhase: ((WindowTarget, String) -> Void)?
    let loanNow: () -> TimeInterval
    private let scheduleLoanExpiry: LoanAlarm
    // Only input and terminal work use this gate, never post-action observations. Draining an
    // in-flight input/held release precedes disarm and restoration, also when expiry wins.
    private let ordinaryInputGate = NSRecursiveLock()
    private var expiredReceipt: (ref: String, outcome: TakeoverOutcome, acknowledged: Bool)?
    private var presentationReceipt: PresentationReceipt?
    private var lastRelease: ReleaseCheckpoint?
    private let revalidate: (WindowTarget) throws -> WindowTarget
    private let takePlan: PlanConsumer
    private let classifyPopupPointer: (ForegroundTakeoverPlanAuthority) -> CGPoint?
    private let beforeFragmentCommit: () -> Void
    private let lock = NSLock()
    private var records: [String: Record] = [:]
    private var beginReserved = false

    init(
        activity: any UserActivityMonitoring,
        activation: any ApplicationActivationControlling,
        cursor: any VirtualCursorPresenting,
        frontmostPID: @escaping () -> pid_t?,
        applicationExists: @escaping (pid_t) -> Bool,
        inputCounts: @escaping () -> [UInt32] = { [] },
        physicalIdleSeconds: @escaping () -> TimeInterval? = { nil },
        presentationWindowMatches: @escaping (WindowTarget) -> Bool = { _ in false },
        traceWindowPhase: ((WindowTarget, String) -> Void)? = nil,
        loanNow: @escaping () -> TimeInterval = ForegroundLoanClock.now,
        scheduleLoanExpiry: @escaping LoanAlarm = ForegroundLoanClock.schedule,
        revalidate: @escaping (WindowTarget) throws -> WindowTarget,
        takePlan: @escaping PlanConsumer,
        attachedLoanSheetMatches: @escaping (WindowTarget, WindowTarget) -> Bool = sameAttachedLoanSheet,
        classifyPopupPointer: @escaping (ForegroundTakeoverPlanAuthority) -> CGPoint? = popupPointerClickPoint,
        beforeFragmentCommit: @escaping () -> Void = {}
    ) {
        self.activity = activity
        self.activation = activation
        self.cursor = cursor
        self.frontmostPID = frontmostPID
        self.applicationExists = applicationExists
        self.inputCounts = inputCounts
        self.physicalIdleSeconds = physicalIdleSeconds
        self.presentationWindowMatches = presentationWindowMatches
        self.traceWindowPhase = traceWindowPhase
        self.loanNow = loanNow
        self.scheduleLoanExpiry = scheduleLoanExpiry
        self.revalidate = revalidate
        self.takePlan = takePlan
        self.attachedLoanSheetMatches = attachedLoanSheetMatches
        self.classifyPopupPointer = classifyPopupPointer
        self.beforeFragmentCommit = beforeFragmentCommit
    }

    func begin(target: WindowTarget, snapshotID: String, planRef: String, stageDigest: String,
               continuedLoan: Bool, loanDeadline: TimeInterval? = nil, continuedLoanToSheet: Bool = false,
               focusConsent: ForegroundFocusConsent?) throws -> TakeoverToken {
        try begin(
            target: target,
            snapshotID: snapshotID,
            planRef: planRef,
            stageDigest: stageDigest,
            declaration: nil, continuedLoan: continuedLoan, loanDeadline: loanDeadline,
            continuedLoanToSheet: continuedLoanToSheet, focusConsent: focusConsent
        )
    }

    func beginFragment(
        target: WindowTarget,
        snapshotID: String,
        planRef: String,
        declaration: ForegroundFragmentDeclaration, focusConsent: ForegroundFocusConsent
    ) throws -> TakeoverToken {
        try begin(
            target: target,
            snapshotID: snapshotID,
            planRef: planRef,
            stageDigest: nil,
            declaration: declaration, focusConsent: focusConsent
        )
    }

    private func begin(
        target: WindowTarget,
        snapshotID: String,
        planRef: String,
        stageDigest: String?,
        declaration: ForegroundFragmentDeclaration?,
        continuedLoan: Bool = false,
        loanDeadline: TimeInterval? = nil,
        continuedLoanToSheet: Bool = false,
        focusConsent: ForegroundFocusConsent?
    ) throws -> TakeoverToken {
        guard !continuedLoanToSheet || continuedLoan else { throw TakeoverError.userActivityPaused }
        guard continuedLoan ? (focusConsent == nil && declaration == nil && loanDeadline != nil) : focusConsent != nil
        else { throw TakeoverError.userActivityPaused }
        lock.lock()
        guard records.isEmpty, !beginReserved else {
            lock.unlock()
            throw TakeoverError.alreadyConsumed
        }
        beginReserved = true
        let prior = lastRelease
        lastRelease = nil
        presentationReceipt = nil
        lock.unlock()

        var committed = false
        defer {
            if !committed {
                lock.lock()
                beginReserved = false
                lock.unlock()
            }
        }

        guard let authority = takePlan(planRef) else { throw TakeoverError.stalePlan }

        if let deadline = loanDeadline {
            let now = loanNow()
            guard deadline > now, deadline <= now + 120 else { throw TakeoverError.loanExpired }
            if let focusConsent, deadline > TimeInterval(focusConsent.maximumFreshLoanDeadlineMS) / 1_000 {
                throw TakeoverError.loanExpired
            }
        }
        if continuedLoan, loanDeadline == nil || prior?.loanDeadline != loanDeadline {
            throw TakeoverError.userActivityPaused
        }
        let fragmentAuthority: ForegroundFragmentAuthority?
        if let declaration {
            do {
                let created = try ForegroundFragmentAuthority(declaration: declaration)
                guard case let .initial(stage)? = authority.fragmentRequest,
                      let dispatcher = authority.dispatcher,
                      let requirements = authority.plan.foregroundFragmentRequirements(actions: authority.actions)
                else { throw ForegroundFragmentAuthorityError.authorityMismatch }
                try created.bindPlannedStage(stage, requirements: requirements, planRef: planRef)
                _ = try dispatcher.sealFragmentDraft(
                    planRef: planRef,
                    actions: authority.actions,
                    stage: declaration.stages[0],
                    authority: stage
                )
                fragmentAuthority = created
            } catch {
                authority.dispatcher?.invalidatePlans()
                throw TakeoverError.authorityMismatch
            }
        } else {
            guard authority.fragmentRequest == nil else {
                authority.dispatcher?.invalidatePlans()
                throw TakeoverError.authorityMismatch
            }
            fragmentAuthority = nil
        }
        let planMatches = authority.plan.planRef == planRef &&
            authority.plan.interactionMode == .foregroundTakeover &&
            authority.plan.requiresTakeover &&
            authority.guardValue.interactionMode == .foregroundTakeover &&
            authority.guardValue.snapshotID == snapshotID &&
            sameSnapshotIdentity(authority.snapshotGuard, authority.guardValue) &&
            authority.plan.matches(actions: authority.actions) &&
            (stageDigest == nil || authority.plan.stageDigest == stageDigest) &&
            exactTarget(authority.target, target)
        guard planMatches else {
            fragmentAuthority?.consume()
            authority.dispatcher?.invalidatePlans()
            throw TakeoverError.authorityMismatch
        }

        let reference = "takeover_\(UUID().uuidString.lowercased())"
        // Start before the potentially blocking PID read. The new tap cannot report events
        // from this handoff interval, including typing that leaves the same app in front.
        let beforeArm = inputCounts()
        let oldPID = frontmostPID()
        traceWindowPhase?(target, "before_begin")
        var sampledBegin = false
        func sampleAfterBegin() {
            guard !sampledBegin else { return }
            sampledBegin = true
            traceWindowPhase?(target, "after_begin")
        }
        defer { sampleAfterBegin() }
        let lease: UserActivitySessionLease
        var activationAttempted = false
        var activeTarget: WindowTarget?
        var popupPointerPoint: CGPoint?
        let notification: UserActivityPauseSignal
        do {
            notification = UserActivityPauseSignal(onOffer: declaration == nil ? nil : { [weak self] in
                self?.pause(reference)
            })
            lease = try activity.arm(marker: AstraEventMarker.random(), notification: notification)
        } catch is UserActivityMonitoringError {
            throw TakeoverError.activityUnavailable
        }

        func checkIdleAtSample(_ consent: ForegroundFocusConsent) throws {
            let idle = physicalIdleSeconds()
            // The idle duration describes this instant, not the end of a later AX lookup.
            // Sample immediately after the HID query, conservatively including that query's latency.
            guard consent.remainedQuiet(idle: idle, checkedAt: loanNow()) else { throw TakeoverError.userActivityPaused }
        }
        // The window server publishes these counters in batches, each dated to the batch's start (every
        // 0.5 s on the macOS 27 test Mac). The press that made the decision can therefore show up after
        // `beforeArm`. A changed count is takeover evidence unless an idle sample taken after it dates
        // every press to before the decision. A press later in the decision's own batch cannot be told
        // apart from the approving one; the activity monitor covers input once it is armed.
        func checkConsentCounts(_ consent: ForegroundFocusConsent) throws {
            guard !beforeArm.isEmpty else { throw TakeoverError.userActivityPaused }
            if inputCounts() != beforeArm { try checkIdleAtSample(consent) }
        }
        func checkActivityAndDeadline() throws {
            do { try activity.assertNotPaused(lease: lease) }
            catch is UserActivityMonitoringError { throw TakeoverError.userActivityPaused }
            if let deadline = loanDeadline, loanNow() >= deadline { throw TakeoverError.loanExpired }
        }
        do {
            if let focusConsent {
                try checkConsentCounts(focusConsent)
                try checkIdleAtSample(focusConsent)
                guard oldPID == focusConsent.frontmostPID, frontmostPID() == focusConsent.frontmostPID else {
                    throw TakeoverError.userActivityPaused
                }
                try checkConsentCounts(focusConsent)
                try checkActivityAndDeadline()
            } else if inputCounts() != beforeArm {
                throw TakeoverError.userActivityPaused
            }
            let current = try revalidate(target)
            guard exactTarget(current, target) else { throw TakeoverError.targetChanged }
            let foregroundTarget = WindowTarget(
                appRef: current.appRef,
                windowRef: current.windowRef,
                pid: current.pid,
                windowID: current.windowID,
                bounds: current.bounds,
                title: current.title,
                axIdentity: current.axIdentity,
                axElement: current.axElement,
                interactionMode: .foregroundTakeover
            )
            let cursorPoint = try initialCursorPoint(actions: authority.actions, target: current)
            // Classify this sealed plan once. A later action consumes the
            // recorded point and rechecks the live popup before delivery.
            popupPointerPoint = classifyPopupPointer(authority)
            if continuedLoan {
                guard let prior, prior.target.pid == current.pid,
                      continuedLoanToSheet
                        ? attachedLoanSheetMatches(current, prior.target)
                        : (prior.target.windowID == current.windowID && prior.target.axIdentity == current.axIdentity),
                      oldPID == prior.previousPID,
                      frontmostPID() == prior.previousPID, inputCounts() == prior.counts
                else { throw TakeoverError.userActivityPaused }
            }
            let focus = FocusTransitionGuard(from: oldPID, to: current.pid, frontmostPID: frontmostPID)
            var awaitingFirstEffect = true
            func checkedFrontmostPID() throws -> pid_t {
                // Re-read foreground AFTER the idle query: switching to another PID, even
                // the intended destination, before our first effect is not our transition.
                if let focusConsent { try checkIdleAtSample(focusConsent) }
                let pid = try focus.check()
                if let focusConsent {
                    guard !awaitingFirstEffect || pid == focusConsent.frontmostPID else { throw TakeoverError.userActivityPaused }
                    try checkConsentCounts(focusConsent)
                }
                try checkActivityAndDeadline()
                awaitingFirstEffect = false
                return pid
            }
            activationAttempted = true
            if let popupPoint = popupPointerPoint {
                _ = try checkedFrontmostPID()
                try activation.activatePopupPointerOnly(foregroundTarget, at: popupPoint)
            } else {
                try activation.activate(foregroundTarget, checkedFrontmostPID: checkedFrontmostPID)
            }
            guard try checkedFrontmostPID() == current.pid else { throw TakeoverError.targetNotFrontmost }
            try cursor.show(at: cursorPoint)
            _ = try checkedFrontmostPID()
            activeTarget = foregroundTarget
            sampleAfterBegin()
        } catch {
            sampleAfterBegin()
            // A yield is terminal, even if the target happens to return to the front during cleanup.
            let yielded = error as? TakeoverError == .userActivityPaused
            let cleanupRecord = Record(
                authority: authority,
                lease: lease,
                popupPointerPoint: popupPointerPoint,
                oldFrontmostPID: oldPID,
                fragmentAuthority: fragmentAuthority,
                restorePreviousFocus: !yielded && (declaration?.restorePreviousFocus ?? true)
            )
            let cleanupOutcome = cleanup(cleanupRecord, allowRestore: activationAttempted)
            if cleanupOutcome.cleanupFailed {
                let cleanupReference = "takeover_cleanup_\(UUID().uuidString.lowercased())"
                lock.lock()
                records[cleanupReference] = cleanupRecord
                lock.unlock()
                throw TakeoverError.cleanupFailed
            }
            if error is VirtualCursorClientError { throw TakeoverError.sidecarFailed }
            if case WindowObservationError.targetNotFrontmost = error {
                throw TakeoverError.targetNotFrontmost
            }
            if let typed = error as? TakeoverError { throw typed }
            if case ActionExecutionError.helperFailed = error { throw error }
            throw TakeoverError.targetChanged
        }

        guard let activeTarget else {
            fragmentAuthority?.consume()
            throw TakeoverError.targetChanged
        }
        let activeAuthority = ForegroundTakeoverPlanAuthority(
            target: activeTarget,
            guardValue: authority.guardValue,
            plan: authority.plan,
            actions: authority.actions,
            application: authority.application,
            dispatcher: authority.dispatcher,
            fragmentRequest: authority.fragmentRequest,
            snapshotGuard: authority.snapshotGuard
        )
        if fragmentAuthority != nil {
            do { try activity.beginFragment(lease: lease) }
            catch {
                // A terminal helper stop does not imply that a person interrupted this loan.
                let monitorUnavailable = error is UserActivityMonitoringError
                let cleanupRecord = Record(
                    authority: activeAuthority,
                    lease: lease,
                    popupPointerPoint: popupPointerPoint,
                    oldFrontmostPID: oldPID,
                    fragmentAuthority: fragmentAuthority,
                    restorePreviousFocus: !monitorUnavailable && (declaration?.restorePreviousFocus ?? true)
                )
                fragmentAuthority?.consume()
                let outcome = cleanup(cleanupRecord, allowRestore: true)
                if outcome.cleanupFailed {
                    lock.lock()
                    records[reference] = cleanupRecord
                    lock.unlock()
                    throw TakeoverError.cleanupFailed
                }
                if monitorUnavailable { throw TakeoverError.activityUnavailable }
                throw error
            }
        }
        let record = Record(
            authority: activeAuthority,
            lease: lease,
            popupPointerPoint: popupPointerPoint,
            oldFrontmostPID: oldPID,
            fragmentAuthority: fragmentAuthority,
            restorePreviousFocus: declaration?.restorePreviousFocus ?? true,
            loanDeadline: loanDeadline,
            loanOrigin: continuedLoanToSheet ? prior?.target : nil
        )
        lock.lock()
        records[reference] = record
        beginReserved = false
        committed = true
        lock.unlock()
        if fragmentAuthority != nil, notification.poll() != nil || activity.paused {
            let outcome = terminateFragment(reference)
            if outcome?.cleanupFailed == true { throw TakeoverError.cleanupFailed }
            throw TakeoverError.activityUnavailable
        }
        if let declaration {
            let timer = DispatchSource.makeTimerSource(queue: .global(qos: .userInitiated))
            timer.schedule(deadline: .now() + .milliseconds(declaration.wallClockLimitMS))
            timer.setEventHandler { [weak self] in self?.expire(reference) }
            lock.lock()
            if records[reference] === record { record.expiryTimer = timer }
            lock.unlock()
            timer.resume()
        } else if let loanDeadline {
            let cancel = scheduleLoanExpiry(loanDeadline) { [weak self] in self?.expireOrdinaryLoan(reference) }
            lock.lock()
            let active = records[reference] === record && !record.terminalClaimed && record.cleanupOutcome == nil
            if active { record.cancelLoanExpiry = cancel }
            lock.unlock()
            if !active { cancel() }
        }
        return TakeoverToken(ref: reference)
    }

    func bindFragmentStage(
        _ takeoverRef: String,
        snapshotID: String,
        planRef: String,
        stage: FragmentStageAuthority
    ) throws {
        guard let next = takePlan(planRef) else { throw TakeoverError.stalePlan }
        var record: Record?
        do {
            lock.lock()
            guard let active = records[takeoverRef],
                  let fragment = active.fragmentAuthority
            else {
                lock.unlock()
                throw TakeoverError.authorityMismatch
            }
            guard !active.terminalClaimed,
                  active.cleanupOutcome == nil,
                  !active.cleanupInProgress,
                  !fragment.isTerminal,
                  !fragment.isConsumed
            else {
                lock.unlock()
                throw TakeoverError.alreadyConsumed
            }
            record = active
            guard foregroundAuthorityMatchesExactTarget(active.authority),
                  foregroundAuthorityMatchesExactTarget(next),
                  !active.actConsumed,
                  case let .continuing(reference, declared)? = next.fragmentRequest,
                  reference == takeoverRef,
                  declared == stage,
                  stage.inputSnapshotID == snapshotID,
                  next.guardValue.snapshotID == snapshotID,
                  sameTargetIdentity(active.authority.target, next.target),
                  let dispatcher = next.dispatcher,
                  let requirements = next.plan.foregroundFragmentRequirements(actions: next.actions),
                  next.plan.interactionMode == .foregroundTakeover,
                  next.plan.requiresTakeover
            else {
                lock.unlock()
                throw TakeoverError.authorityMismatch
            }
            lock.unlock()
            try fragment.bindPlannedStage(stage, requirements: requirements, planRef: planRef)
            _ = try dispatcher.sealFragmentDraft(
                planRef: planRef,
                actions: next.actions,
                stage: fragment.declaration.stages[stage.stageIndex],
                authority: stage
            )
            let nextPopupPoint = classifyPopupPointer(next)
            lock.lock()
            guard records[takeoverRef] === active, !active.terminalClaimed else {
                lock.unlock()
                throw TakeoverError.authorityMismatch
            }
            active.authority = next
            // A fragment replan replaces the sealed action/snapshot authority.
            // Never carry a prior stage's popup point into its next stage.
            active.popupPointerPoint = nextPopupPoint
            lock.unlock()
        } catch {
            next.dispatcher?.invalidatePlans()
            record?.fragmentAuthority?.consume()
            if record != nil { terminateFragment(takeoverRef) }
            throw TakeoverError.authorityMismatch
        }
    }

    func consumeFragment(
        _ takeoverRef: String,
        actions: [NativeAction],
        stage: FragmentStageAuthority,
        planRef: String
    ) throws -> DispatchPlan {
        lock.lock()
        guard let record = records[takeoverRef],
              let fragment = record.fragmentAuthority,
              record.authority.fragmentRequest?.authority == stage
        else {
            lock.unlock()
            throw TakeoverError.authorityMismatch
        }
        lock.unlock()
        do { try fragment.beginStage(stage, planRef: planRef) }
        catch {
            fragment.consume()
            _ = cleanup(record, allowRestore: false)
            throw TakeoverError.authorityMismatch
        }
        do { return try consume(takeoverRef, actions: actions) }
        catch {
            fragment.consume()
            terminateFragment(takeoverRef)
            throw error
        }
    }

    func finishFragmentStage(
        _ takeoverRef: String,
        stage: FragmentStageAuthority,
        planRef: String,
        succeeded: Bool
    ) {
        lock.lock()
        let record = records[takeoverRef]
        lock.unlock()
        guard let record, let fragment = record.fragmentAuthority else { return }
        fragment.finishStage(stage, planRef: planRef, succeeded: succeeded)
        if !succeeded { terminateFragment(takeoverRef) }
    }

    @discardableResult
    func commitFragmentStage(
        _ takeoverRef: String,
        commit: FragmentStageCommit,
        observedTarget: WindowTarget?,
        observedGuard: ActionGuard
    ) throws -> FragmentStageCommitOutcome {
        lock.lock()
        guard let record = records[takeoverRef], let fragment = record.fragmentAuthority else {
            lock.unlock()
            throw TakeoverError.alreadyConsumed
        }
        guard !record.terminalClaimed,
              record.cleanupOutcome == nil,
              !record.cleanupInProgress,
              !record.commitInProgress,
              !fragment.isTerminal,
              !fragment.isConsumed
        else {
            lock.unlock()
            throw TakeoverError.alreadyConsumed
        }
        guard foregroundAuthorityMatchesExactTarget(record.authority),
              let observedTarget,
              observedTarget.interactionMode == .foregroundTakeover,
              observedGuard.interactionMode == .foregroundTakeover,
              observedGuard.snapshotID == commit.freshSnapshotID,
              sameTargetIdentity(record.authority.target, observedTarget),
              guardMatchesExactTarget(observedGuard, record.authority.target)
        else {
            lock.unlock()
            terminateFragment(takeoverRef)
            throw TakeoverError.alreadyConsumed
        }
        record.commitInProgress = true
        lock.unlock()
        beforeFragmentCommit()
        let terminal: Bool
        do { terminal = try fragment.commit(commit) }
        catch {
            fragment.consume()
            lock.lock()
            record.commitInProgress = false
            record.terminationPending = true
            lock.unlock()
            let outcome = terminateFragment(takeoverRef)
            if outcome?.cleanupFailed == true { throw TakeoverError.cleanupFailed }
            throw TakeoverError.authorityMismatch
        }
        lock.lock()
        record.commitInProgress = false
        let mustTerminate = terminal || record.terminationPending
        if mustTerminate {
            record.terminationPending = false
            record.terminalClaimed = true
            fragment.consume()
        } else if records[takeoverRef] === record {
            record.actConsumed = false
        }
        lock.unlock()
        guard mustTerminate else {
            return FragmentStageCommitOutcome(terminal: false, takeover: nil)
        }
        let outcome = cleanup(record, allowRestore: terminal && record.restorePreviousFocus)
        lock.lock()
        if outcome.cleanupFailed {
            record.terminalClaimed = false
        } else if records[takeoverRef] === record {
            records.removeValue(forKey: takeoverRef)
        }
        lock.unlock()
        if outcome.cleanupFailed { throw TakeoverError.cleanupFailed }
        guard terminal else { throw TakeoverError.alreadyConsumed }
        return FragmentStageCommitOutcome(terminal: true, takeover: outcome)
    }

    func fragmentObservationTarget(for selected: WindowTarget) -> WindowTarget? {
        lock.lock()
        defer { lock.unlock() }
        let matching = records.values.filter { record in
            !record.terminalClaimed &&
                record.cleanupOutcome == nil &&
                !record.cleanupInProgress &&
                record.actConsumed &&
                record.fragmentAuthority?.permitsFreshObservation == true &&
                foregroundAuthorityMatchesExactTarget(record.authority) &&
                sameTargetIdentity(record.authority.target, selected)
        }
        guard matching.count == 1, let target = matching.first?.authority.target else { return nil }
        return WindowTarget(
            appRef: target.appRef,
            windowRef: target.windowRef,
            pid: target.pid,
            windowID: target.windowID,
            bounds: target.bounds,
            title: target.title,
            axIdentity: target.axIdentity,
            axElement: target.axElement,
            interactionMode: .foregroundTakeover
        )
    }

    private func pause(_ takeoverRef: String) {
        terminateFragment(takeoverRef)
    }

    private func expire(_ takeoverRef: String) {
        terminateFragment(takeoverRef)
    }

    func cancelFragment(_ takeoverRef: String) {
        terminateFragment(takeoverRef)
    }

    @discardableResult
    private func terminateFragment(_ takeoverRef: String) -> TakeoverOutcome? {
        lock.lock()
        guard let record = records[takeoverRef], !record.terminalClaimed else {
            lock.unlock()
            return nil
        }
        if record.commitInProgress {
            record.terminationPending = true
            lock.unlock()
            return nil
        }
        record.terminalClaimed = true
        record.fragmentAuthority?.consume()
        lock.unlock()
        let outcome = cleanup(record, allowRestore: false)
        lock.lock()
        if outcome.cleanupFailed {
            record.terminalClaimed = false
        } else if records[takeoverRef] === record {
            records.removeValue(forKey: takeoverRef)
        }
        lock.unlock()
        return outcome
    }

    func consume(_ takeoverRef: String, actions: [NativeAction]) throws -> DispatchPlan {
        lock.lock()
        if expiredReceipt?.ref == takeoverRef {
            lock.unlock()
            throw TakeoverError.loanExpired  // Do not invalidate a newer, unrelated borrow.
        }
        guard let record = records[takeoverRef] else {
            lock.unlock()
            // Unrecognized refs (including evicted receipts) own no other record's teardown.
            throw TakeoverError.alreadyConsumed
        }
        guard !record.actConsumed, !record.terminalClaimed, record.cleanupOutcome == nil else {
            lock.unlock()
            throw TakeoverError.alreadyConsumed
        }
        if let deadline = record.loanDeadline, loanNow() >= deadline {
            lock.unlock()
            throw TakeoverError.loanExpired
        }
        record.actConsumed = true
        let matches = record.authority.actions == actions &&
            record.authority.plan.matches(actions: actions) &&
            InputDispatcher.digest(actions) == InputDispatcher.digest(record.authority.actions)
        lock.unlock()
        guard matches else {
            _ = cleanup(record, allowRestore: record.fragmentAuthority == nil)
            throw TakeoverError.authorityMismatch
        }
        return record.authority.plan
    }

    func executionAuthority(
        for takeoverRef: String,
        snapshotID: String,
        planRef: String,
        consumedGuard: ActionGuard?
    ) throws -> ForegroundTakeoverExecutionAuthority {
        lock.lock()
        guard let record = records[takeoverRef],
              record.actConsumed,
              !record.terminalClaimed,
              record.cleanupOutcome == nil
        else {
            lock.unlock()
            throw TakeoverError.alreadyConsumed
        }
        let matches = record.authority.plan.planRef == planRef &&
            record.authority.guardValue.snapshotID == snapshotID &&
            consumedGuard.map { sameSnapshotAuthority($0, record.authority.snapshotGuard) } == true
        let planAuthority = record.authority
        let popupPointerPoint = record.popupPointerPoint
        let lease = record.lease
        lock.unlock()
        guard matches else {
            _ = cleanup(record, allowRestore: record.fragmentAuthority == nil)
            throw TakeoverError.authorityMismatch
        }
        return ForegroundTakeoverExecutionAuthority(
            planAuthority: planAuthority,
            lease: lease,
            popupPointerPoint: popupPointerPoint,
            loanDeadline: record.loanDeadline
        )
    }

    func finishOrdinaryAct(_ ref: String, result: CooperativeActionResult) {
        lock.lock()
        defer { lock.unlock() }
        guard let record = records[ref], record.consumedOneShot, !record.terminalClaimed, record.cleanupOutcome == nil else { return }
        let count = record.authority.actions.count, batch = result.batch
        record.completedOrdinaryAct = count > 0 && result.error == nil && batch.error == nil && batch.lastAcknowledgedAction == count - 1
            && batch.outcomes.count == count && batch.outcomes.enumerated().allSatisfy { index, item in
                // A final acknowledged entry may request a fresh observation; an unexecuted
                // suffix or a failed checkpoint cannot satisfy the complete batch receipt.
                item.index == index && item.ok && item.error == nil && (!item.observationRequired || index == count - 1)
            }
    }

    private struct PresentationProof {
        let id: UUID
        let lease: UserActivitySessionLease
        let counts: [UInt32]
        let expires: TimeInterval
        let sameApp: Bool
        let sameWindow: Bool
    }

    // An AX/WindowServer lookup may stall. Pin only identity and lease while reading, not
    // cleanup authority: close or a competing terminal request can still restore immediately.
    private func inspectPresentation(_ ref: String) -> PresentationProof? {
        let id = UUID()
        guard let (target, lease) = lock.withLock({ () -> (WindowTarget, UserActivitySessionLease)? in
            guard let record = records[ref], record.consumedOneShot, record.completedOrdinaryAct,
                  record.cleanupOutcome == nil, !record.terminalClaimed else { return nil }
            record.presentationProbe = id
            return (record.authority.target, record.lease)
        }) else { return nil }
        let expires = loanNow() + 1, counts = inputCounts()
        let beganInTarget = frontmostPID() == target.pid
        let exact = beganInTarget && presentationWindowMatches(target)
        return PresentationProof(id: id, lease: lease, counts: counts, expires: expires,
            sameApp: beganInTarget && frontmostPID() == target.pid, sameWindow: exact)
    }

    func end(_ takeoverRef: String, allowRestore: Bool, requirePresentationStatus: Bool = false) throws -> TakeoverOutcome {
        guard !(allowRestore && requirePresentationStatus) else { throw TakeoverError.authorityMismatch }
        let proof = requirePresentationStatus ? inspectPresentation(takeoverRef) : nil
        let terminal = try withOrdinaryInput {
            try endUnderInputGate(takeoverRef, allowRestore: allowRestore, requirePresentationStatus: requirePresentationStatus, proof: proof)
        }
        switch terminal {
        case let .finished(outcome): return outcome
        case let .verify(target, pending): return try finishPresentationProof(target: target, pending: pending)
        }
    }

    private enum TerminalDecision {
        case finished(TakeoverOutcome)
        case verify(WindowTarget, PresentationReceipt)
    }

    private func endUnderInputGate(_ takeoverRef: String, allowRestore: Bool, requirePresentationStatus: Bool,
                                   proof: PresentationProof?) throws -> TerminalDecision {
        lock.lock()
        if let receipt = expiredReceipt, receipt.ref == takeoverRef {
            guard !receipt.acknowledged else { lock.unlock(); throw TakeoverError.alreadyConsumed }
            expiredReceipt?.acknowledged = true
            lock.unlock()
            return .finished(receipt.outcome)
        }
        guard let record = records[takeoverRef], !record.terminalClaimed else {
            lock.unlock()
            throw TakeoverError.alreadyConsumed
        }
        if requirePresentationStatus && record.fragmentAuthority != nil { lock.unlock(); throw TakeoverError.authorityMismatch }
        if let proof, proof.lease !== record.lease || proof.id != record.presentationProbe {
            lock.unlock(); throw TakeoverError.alreadyConsumed
        }
        let eligible = !allowRestore && record.consumedOneShot && record.completedOrdinaryAct && record.cleanupOutcome == nil
        record.terminalClaimed = true
        lock.unlock()
        var yieldToUser = false
        var presenting = eligible && !requirePresentationStatus
        if let proof {
            yieldToUser = !proof.sameApp || proof.counts != inputCounts()
            do {
                try activity.assertNotPaused(lease: record.lease)
                presenting = eligible && proof.sameWindow && !yieldToUser && loanNow() < proof.expires && !proof.counts.isEmpty
            } catch is UserActivityMonitoringError { yieldToUser = true }
            catch { /* Internal shutdown is not human input; conditionally restore. */ }
        }
        // Merely beginning or consuming a plan does not authorize leaving it in front.
        let outcome = cleanup(record, allowRestore: !yieldToUser && (allowRestore || (record.fragmentAuthority == nil && !presenting)),
            observedCounts: proof?.counts)
        var rollback: PresentationReceipt?
        var presented = false
        if presenting && !outcome.cleanupFailed {
            let targetPID = record.authority.target.pid
            let uninterrupted = !record.releaseInterrupted && !record.releaseCounts.isEmpty
            if let proof {
                if uninterrupted && inputCounts() == record.releaseCounts {
                    // Publish rollback ownership, NOT a successful presentation. A new borrow,
                    // cancel or invalidate can consume/revoke it while the final read is blocked.
                    rollback = PresentationReceipt(ref: takeoverRef, expires: loanNow() + 15, targetPID: targetPID,
                        previousPID: record.oldFrontmostPID, counts: record.releaseCounts, pendingProof: proof.id)
                }
            } else {
                presented = uninterrupted && frontmostPID() == targetPID && inputCounts() == record.releaseCounts
                rollback = PresentationReceipt(ref: takeoverRef, expires: loanNow() + 15, targetPID: targetPID,
                    previousPID: presented ? record.oldFrontmostPID : nil, counts: record.releaseCounts)
            }
        }
        lock.lock()
        if outcome.cleanupFailed {
            record.terminalClaimed = false
        } else if records[takeoverRef] === record {
            records.removeValue(forKey: takeoverRef)
            presentationReceipt = rollback
            let loanTarget = record.loanOrigin ?? record.authority.target
            if allowRestore, record.actConsumed, let deadline = record.loanDeadline, loanNow() < deadline, outcome.restoration == .restored,
               let previousPID = record.oldFrontmostPID, loanTarget.axIdentity != nil,
               !record.releaseCounts.isEmpty {
                lastRelease = ReleaseCheckpoint(loanDeadline: deadline, target: loanTarget,
                    previousPID: previousPID, counts: record.releaseCounts)
            }
        }
        lock.unlock()
        if let rollback, rollback.pendingProof != nil { return .verify(record.authority.target, rollback) }
        return .finished(TakeoverOutcome(started: outcome.started, restoration: outcome.restoration, cleanupFailed: outcome.cleanupFailed, presented: presented))
    }

    private func finishPresentationProof(target: WindowTarget, pending: PresentationReceipt) throws -> TakeoverOutcome {
        let deadline = loanNow() + 1
        let beganInTarget = frontmostPID() == target.pid
        let matches = beganInTarget && presentationWindowMatches(target)
        let stillInTarget = beganInTarget && frontmostPID() == target.pid
        // No AX/WindowServer read above held any gate, or held the live takeover open.
        return try withOrdinaryInput {
            let unchanged = inputCounts() == pending.counts
            lock.lock()
            guard !beginReserved, records.isEmpty, var current = presentationReceipt, current.ref == pending.ref,
                  current.pendingProof == pending.pendingProof else { lock.unlock(); throw TakeoverError.alreadyConsumed }
            if matches && stillInTarget && unchanged && loanNow() < deadline && loanNow() < pending.expires {
                current.pendingProof = nil
                presentationReceipt = current
                lock.unlock()
                return TakeoverOutcome(started: true, restoration: .preservedUserFocus, presented: true)
            }
            presentationReceipt = nil
            guard stillInTarget && unchanged, let oldPID = current.previousPID else {
                lock.unlock(); return TakeoverOutcome(started: true, restoration: .preservedUserFocus)
            }
            beginReserved = true
            lock.unlock()
            defer { lock.withLock { beginReserved = false } }
            return TakeoverOutcome(started: true, restoration: restoreFocus(targetPID: target.pid, oldPID: oldPID,
                counts: current.counts, validUntil: current.expires))
        }
    }

    func cancelPresentation(takeoverRef: String) throws -> TakeoverOutcome {
        ordinaryInputGate.lock()
        defer { ordinaryInputGate.unlock() }
        lock.lock()
        guard !beginReserved, records.isEmpty, let receipt = presentationReceipt, receipt.ref == takeoverRef else {
            lock.unlock()
            throw TakeoverError.alreadyConsumed
        }
        presentationReceipt = nil
        beginReserved = true  // Do not race a new borrow against external restoration effects.
        lock.unlock()
        defer { lock.lock(); beginReserved = false; lock.unlock() }
        guard loanNow() < receipt.expires, let oldPID = receipt.previousPID else {
            return TakeoverOutcome(started: true, restoration: .preservedUserFocus)
        }
        return TakeoverOutcome(started: true, restoration: restoreFocus(targetPID: receipt.targetPID,
            oldPID: oldPID, counts: receipt.counts, validUntil: receipt.expires))
    }

    func discardPresentationReceipt() {
        withOrdinaryInput { revokePresentation(restorePending: true) }
    }

    // Called under the input gate. A confirmed presentation stays put on close; an unfinished
    // one still owes a conditional return. Claim it before restoring, never after an AX read.
    private func revokePresentation(restorePending: Bool) {
        lock.lock()
        let receipt = presentationReceipt
        presentationReceipt = nil
        guard restorePending, let receipt, receipt.pendingProof != nil, let oldPID = receipt.previousPID,
              !beginReserved, records.isEmpty else { lock.unlock(); return }
        beginReserved = true
        lock.unlock()
        defer { lock.withLock { beginReserved = false } }
        _ = restoreFocus(targetPID: receipt.targetPID, oldPID: oldPID, counts: receipt.counts, validUntil: receipt.expires)
    }

    @discardableResult
    func checkPresentationObservation(_ ref: String, checkFrontmost: Bool = true) throws -> pid_t {
        lock.lock()
        guard let record = records[ref], record.consumedOneShot, !record.terminalClaimed, record.cleanupOutcome == nil else {
            lock.unlock()
            throw TakeoverError.authorityMismatch
        }
        let targetPID = record.authority.target.pid, lease = record.lease
        lock.unlock()
        if checkFrontmost, frontmostPID() != targetPID { throw TakeoverError.userActivityPaused }
        do { try activity.assertNotPaused(lease: lease) }
        catch is UserActivityMonitoringError { throw TakeoverError.userActivityPaused }
        return targetPID
    }

    func withOrdinaryInput<T>(_ work: () throws -> T) rethrows -> T {
        ordinaryInputGate.lock()
        defer { ordinaryInputGate.unlock() }
        return try work()
    }

    private func expireOrdinaryLoan(_ ref: String) {
        ordinaryInputGate.lock()
        defer { ordinaryInputGate.unlock() }
        lock.lock()
        guard let record = records[ref], let deadline = record.loanDeadline, loanNow() >= deadline,
              !record.terminalClaimed else { lock.unlock(); return }
        record.terminalClaimed = true
        lock.unlock()
        let outcome = cleanup(record, allowRestore: true)
        lock.lock()
        if outcome.cleanupFailed {
            record.terminalClaimed = false  // Keep authority for an exact held-release retry.
        } else if records[ref] === record {
            records.removeValue(forKey: ref)
            expiredReceipt = (ref, outcome, false)  // Outcome only, never input or renewal authority.
        }
        lock.unlock()
    }

    func invalidate(allowRestore: Bool, refreshingTargets: Bool = false) {
        ordinaryInputGate.lock()
        defer { ordinaryInputGate.unlock() }
        revokePresentation(restorePending: allowRestore || refreshingTargets)
        lock.lock()
        if !refreshingTargets || !records.isEmpty { lastRelease = nil }
        let active = records.compactMap { reference, record -> (String, Record)? in
            guard !record.terminalClaimed else { return nil }
            record.terminalClaimed = true
            return (reference, record)
        }
        lock.unlock()
        active.forEach { reference, record in
            // An unrelated catalog/selection can invalidate a borrow but cannot present its
            // result. Return an ordinary loan conditionally; fragments retain their own policy.
            let returnOrdinaryLoan = refreshingTargets && record.fragmentAuthority == nil
            let outcome = cleanup(record, allowRestore: allowRestore || returnOrdinaryLoan)
            lock.lock()
            if outcome.cleanupFailed {
                record.terminalClaimed = false
            } else if records[reference] === record {
                records.removeValue(forKey: reference)
            }
            lock.unlock()
        }
    }

    private func cleanup(_ record: Record, allowRestore: Bool, observedCounts: [UInt32]? = nil) -> TakeoverOutcome {
        lock.lock()
        if record.cleanupInProgress {
            let outcome = record.cleanupOutcome ?? TakeoverOutcome(
                started: true,
                restoration: .preservedUserFocus,
                cleanupFailed: true
            )
            lock.unlock()
            return outcome
        }
        if let outcome = record.cleanupOutcome, !outcome.cleanupFailed {
            lock.unlock()
            return outcome
        }
        // Reserve cleanup before calling external components so re-entry cannot
        // repeat restoration or teardown authority.
        record.cleanupInProgress = true
        record.expiryTimer?.cancel()
        record.expiryTimer = nil
        let cancelLoanExpiry = record.cancelLoanExpiry
        record.cancelLoanExpiry = nil
        record.cleanupOutcome = TakeoverOutcome(
            started: true,
            restoration: .preservedUserFocus,
            cleanupFailed: true
        )
        lock.unlock()

        traceWindowPhase?(record.authority.target, "before_end")
        defer { traceWindowPhase?(record.authority.target, "after_end") }
        cancelLoanExpiry?()
        cursor.hide()
        cursor.close()
        activity.endFragment(lease: record.lease)
        let cleanupFailed: Bool
        do {
            cleanupFailed = try !activity.cleanupHeldInputs(lease: record.lease).succeeded
        } catch {
            cleanupFailed = true
        }
        if cleanupFailed {
            let outcome = TakeoverOutcome(
                started: true,
                restoration: .preservedUserFocus,
                cleanupFailed: true
            )
            lock.lock()
            record.cleanupInProgress = false
            record.cleanupOutcome = outcome
            lock.unlock()
            return outcome
        }
        // Take the baseline while the tap still owns this batch; do not miss typing during disarm.
        record.releaseCounts = inputCounts()
        let interrupted = (try? activity.disarm(lease: record.lease)) ?? true
        record.releaseInterrupted = interrupted || (observedCounts.map { $0 != record.releaseCounts } ?? false)
        let outcome = TakeoverOutcome(
            started: true,
            restoration: restoreFocus(record, allowed: allowRestore && !record.releaseInterrupted),
            cleanupFailed: cleanupFailed
        )
        lock.lock()
        record.cleanupInProgress = false
        record.cleanupOutcome = outcome
        lock.unlock()
        return outcome
    }

    private func restoreFocus(_ record: Record, allowed: Bool) -> TakeoverRestoration {
        guard allowed, record.restorePreviousFocus, let oldPID = record.oldFrontmostPID else { return .preservedUserFocus }
        return restoreFocus(targetPID: record.authority.target.pid, oldPID: oldPID, counts: record.releaseCounts)
    }

    private func restoreFocus(targetPID: pid_t, oldPID: pid_t, counts: [UInt32], validUntil: TimeInterval? = nil) -> TakeoverRestoration {
        // The tap was drained and removed. Keep its pre-disarm HID baseline for *every* retry
        // and for the final check, not just the decision to enter the LaunchServices controller.
        let focus = FocusTransitionGuard(from: targetPID, to: oldPID, frontmostPID: frontmostPID) { [inputCounts, loanNow] in
            guard inputCounts() == counts, validUntil.map({ loanNow() < $0 }) ?? true else { throw TakeoverError.userActivityPaused }
        }
        do {
            guard try focus.check() == targetPID else { return .preservedUserFocus }
            if oldPID != targetPID {
                guard applicationExists(oldPID) else { return .preservedUserFocus }
                try activation.restore(pid: oldPID, checkedFrontmostPID: focus.check)
            }
            return try focus.check() == oldPID ? .restored : .restoreFailed
        } catch TakeoverError.userActivityPaused {
            return .preservedUserFocus
        } catch {
            // Even a failed external call may have blocked while the user resumed work.
            return (try? focus.check()) == nil ? .preservedUserFocus : .restoreFailed
        }
    }

}

final class ForegroundPlanExecutor {
    private let activity: any UserActivityMonitoring
    private let performer: any ActionProviding
    private let pidExecutor: PIDTargetedActionExecutor
    private let keyboardExecutor: ForegroundKeyboardExecutor?
    private let now: () -> TimeInterval
    private let waitSleeper: (TimeInterval) -> Void
    private let effects: AXActionEffectVerifier
    private let pointerOnlyPreflightState: (() throws -> ActionTargetState)?

    init(
        activity: any UserActivityMonitoring,
        performer: any ActionProviding,
        pidExecutor: PIDTargetedActionExecutor,
        keyboardExecutor: ForegroundKeyboardExecutor? = nil,
        now: @escaping () -> TimeInterval = ForegroundLoanClock.now,
        waitSleeper: @escaping (TimeInterval) -> Void = { Thread.sleep(forTimeInterval: $0) },
        effectReader: any AXEffectReading = SystemAXEffectReader(),
        pointerOnlyPreflightState: (() throws -> ActionTargetState)? = nil
    ) {
        self.activity = activity
        self.performer = performer
        self.pidExecutor = pidExecutor
        self.keyboardExecutor = keyboardExecutor
        self.now = now
        self.waitSleeper = waitSleeper
        self.effects = AXActionEffectVerifier(reader: effectReader, clock: now, sleeper: waitSleeper)
        self.pointerOnlyPreflightState = pointerOnlyPreflightState
    }

    func run(
        expected: ActionGuard,
        application: PIDTargetApplication,
        lease: UserActivitySessionLease,
        entries: [PlannedDispatchEntry],
        loanDeadline: TimeInterval? = nil,
        managesActivityFragment: Bool = true
    ) -> PIDTargetedActionResult {
        // A fresh batch, preflight or wait never restarts the loan. The input backends use <= for their deadlines.
        let deadline = min(now() + maximumForegroundExecutionSeconds, loanDeadline?.nextDown ?? .infinity)
        guard now() <= deadline else { return stopped(error: .actionTimeout) }
        let plannedMilliseconds = entries.reduce(0) { sum, entry in
            sum + (entry.source.kind == .wait ? (entry.source.durationMS ?? 0)
                : entry.source.kind == .drag ? (entry.source.durationMS ?? 300) : 0)
        }
        guard plannedMilliseconds <= maximumNativeWaitMilliseconds else { return stopped(error: .actionTimeout) }
        let preparedPID: PIDTargetedPreparedPlan
        let preparedKeyboard: ForegroundKeyboardPreparedPlan?
        do {
            try preflight(expected: expected, entries: entries)
            preparedPID = try pidExecutor.preflight(
                expected: expected,
                application: application,
                marker: lease.marker,
                entries: entries
            )
            // 键盘执行器服务**两个**后端（见下面 case .foregroundKeyboard / case .pidKeyboard 都用
            // preparedKeyboard）。原来只筛 .foregroundKeyboard ⇒ 一条 .pidKeyboard 的文本条目会让
            // preparedKeyboard 停在 nil，执行阶段落到 else 分支静默返回 backgroundActionUnsupported：
            // 实机（2026-09-03 20:56，Safari oMLX）计划合法（cooperativeError=nil、entries=1）、
            // 一个事件都没投、且不落任何日志 —— Safari 的 text 授权恰好只在 pid_keyboard cell 里。
            let keyboardEntries = entries.filter {
                $0.backend == .foregroundKeyboard || $0.backend == .pidKeyboard
            }
            if keyboardEntries.isEmpty {
                preparedKeyboard = nil
            } else {
                guard let keyboardExecutor else {
                    // 本文件原来**零诊断**：整条接管执行路径的拒绝都不落日志，实机排查
                    // "计划合法却打不进字"只能靠猜（2026-09-03 一整晚）。补齐点名。
                    logActionRejected(
                        "FG-KB-EXECUTOR-MISSING entries=\(keyboardEntries.count) "
                            + "pidActions=\(entries.filter { $0.backend == .pidKeyboard }.count)"
                    )
                    throw InputDispatchError.backgroundActionUnsupported
                }
                preparedKeyboard = try keyboardExecutor.preflight(
                    expected: expected,
                    application: application,
                    marker: lease.marker,
                    entries: entries
                )
            }
        } catch PIDTargetedActionFailure.compatibilityDisabled {
            logActionRejected("FG-COMPAT-DENIED backend=pid bundle=\(application.bundleIdentifier) v=\(application.version)")
            return stopped(cooperativeError: .backgroundActionUnsupported)
        } catch ForegroundKeyboardFailure.compatibilityDisabled {
            logActionRejected("FG-COMPAT-DENIED backend=foregroundKeyboard bundle=\(application.bundleIdentifier) v=\(application.version)")
            return stopped(cooperativeError: .backgroundActionUnsupported)
        } catch InputDispatchError.backgroundActionUnsupported {
            logActionRejected("FG-COMPAT-DENIED backend=other bundle=\(application.bundleIdentifier) v=\(application.version)")
            return stopped(cooperativeError: .backgroundActionUnsupported)
        } catch let error as ActionExecutionError {
            logActionRejected("FG-PREFLIGHT error=\(error)")
            return stopped(error: error)
        } catch {
            logActionRejected("FG-PREFLIGHT error=other")
            return stopped(error: .helperFailed)
        }

        if managesActivityFragment {
            do {
                try activity.beginFragment(lease: lease)
            } catch is UserActivityMonitoringError {
                return stopped(cooperativeError: .userActivityPaused)
            } catch {
                return stopped(error: .helperFailed)
            }
        }
        defer {
            if managesActivityFragment { activity.endFragment(lease: lease) }
        }

        var outcomes: [ActionOutcome] = []
        var acknowledged = -1
        var priorNonWaitInputMayHaveStarted = false
        for entry in entries {
            guard now() <= deadline else {
                return PIDTargetedActionResult(outcomes: outcomes, lastAcknowledgedAction: acknowledged,
                    error: .actionTimeout, cooperativeError: nil)
            }
            let result: PIDTargetedActionResult
            switch entry.backend {
            case .axOpen:
                result = stopped(error: .invalidAction)
            case .pidPointer, .foregroundPointer:
                result = pidExecutor.executePrepared(
                    sourceIndex: entry.sourceIndex,
                    from: preparedPID,
                    expected: expected,
                    lease: lease,
                    batchDeadline: deadline
                )
            case .axPress, .axIncrement, .axDecrement, .axSelectedText, .wait:
                result = executeResolved(entry, expected: expected, lease: lease, deadline: deadline)
            case .foregroundKeyboard:
                if let keyboardExecutor, let preparedKeyboard {
                    do {
                        var witness: AXKeyboardRangeWitness?
                        var validateComposition: (() throws -> Void)?
                        if entry.source.kind == .type, let ref = entry.source.elementRef {
                            let element: ActionElement
                            if let original = performer.element(reference: ref, snapshotID: expected.snapshotID) {
                                element = original
                            } else {
                                let allowFallback = priorNonWaitInputMayHaveStarted && entry.source.textMatch == nil
                                guard allowFallback,
                                      let focused = performer.focusedBoundTextElement(reference: ref, snapshotID: expected.snapshotID)
                                else {
                                    logActionRejected("TYPE-ELEMENT index=\(entry.sourceIndex) stale fallback=\(allowFallback ? "unavailable" : "not_allowed")")
                                    throw ActionExecutionError.staleSnapshot
                                }
                                logActionRejected("TYPE-ELEMENT index=\(entry.sourceIndex) source=focused_identity")
                                element = focused
                            }
                            if entry.source.textMatch != nil {
                                witness = try performer.selectedUnicodeWitness(for: entry.source, element: element)
                            }
                            validateComposition = {
                                if self.performer.textComposition(of: element) == .marked {
                                    throw ActionExecutionError.textCompositionActive
                                }
                            }
                        }
                        result = keyboardExecutor.executePrepared(sourceIndex: entry.sourceIndex, from: preparedKeyboard,
                            expected: expected, lease: lease, batchDeadline: deadline,
                            batchInputStarted: priorNonWaitInputMayHaveStarted, rangeWitness: witness,
                            validateComposition: validateComposition,
                            validateSave: entry.source.saveNewCopyTo == nil ? nil : { try self.performer.validateSaveDestination(entry.source) })
                    } catch let error as ActionExecutionError { result = stopped(error: error) }
                    catch { result = stopped(error: .helperFailed) }
                } else {
                    result = stopped(cooperativeError: .backgroundActionUnsupported)
                }
            case .pidKeyboard:
                if let keyboardExecutor, let preparedKeyboard {
                    result = keyboardExecutor.executePrepared(
                        sourceIndex: entry.sourceIndex,
                        from: preparedKeyboard,
                        expected: expected,
                        lease: lease,
                        batchDeadline: deadline,
                        batchInputStarted: priorNonWaitInputMayHaveStarted
                    )
                } else {
                    result = stopped(cooperativeError: .backgroundActionUnsupported)
                }
            }
            outcomes.append(contentsOf: result.outcomes)
            if result.error != nil || result.cooperativeError != nil {
                logActionRejected("FG-EXECUTE index=\(entry.sourceIndex) backend=\(entry.backend)"
                    + " error=\(result.error.map { "\($0)" } ?? "none")"
                    + " cooperative=\(result.cooperativeError.map { "\($0)" } ?? "none")")
            }
            guard result.error == nil, result.cooperativeError == nil else {
                let reportedError = priorNonWaitInputMayHaveStarted && observationFailed(result)
                    ? ActionExecutionError.unknownOutcome
                    : result.error
                // A mixed batch may already have changed the application before
                // the next key's preflight fails. Keep its conservative batch
                // error consistent with the current outcome on the wire, while
                // preserving the original cause in bounded input diagnostics.
                if reportedError == .unknownOutcome, result.cooperativeError == nil {
                    if outcomes.last?.index == entry.sourceIndex, let current = outcomes.last {
                        outcomes[outcomes.count - 1] = ActionOutcome(
                            index: current.index, ok: false, error: .unknownOutcome,
                            inputDiagnostics: current.inputDiagnostics, axErrorRaw: current.axErrorRaw
                        )
                    } else {
                        let keyboard = entry.backend == .foregroundKeyboard || entry.backend == .pidKeyboard
                        let count = entry.source.kind == .type ? 0 : nil
                        let diagnostics = keyboard ? KeyboardFailureDiagnostics(
                            stage: .beforeKeyDown, cause: result.error, userActivityPaused: false,
                            inputMayHaveStarted: false, cleanupFailed: false,
                            dispatchedCharacters: count, uncertainCharacters: count
                        ) : nil
                        outcomes.append(ActionOutcome(index: entry.sourceIndex, ok: false, error: .unknownOutcome,
                            inputDiagnostics: diagnostics))
                    }
                }
                return PIDTargetedActionResult(
                    outcomes: outcomes,
                    lastAcknowledgedAction: acknowledged,
                    error: reportedError,
                    cooperativeError: result.cooperativeError,
                    cleanupFailed: result.cleanupFailed
                )
            }
            acknowledged = entry.sourceIndex
            if result.outcomes.last?.observationRequired == true {
                // A following keyboard entry bound to one text field may still start when the
                // exact validation of its own first event already passes: Cmd+L restyles the
                // address bar it then types into. Anything else waits for a fresh observation.
                let nextIndex = entry.sourceIndex + 1
                guard entry.source.textMatch == nil, nextIndex < entries.count,
                      entries[nextIndex].backend == .foregroundKeyboard || entries[nextIndex].backend == .pidKeyboard,
                      let keyboardExecutor, let preparedKeyboard,
                      keyboardExecutor.boundTextFieldEntryMayStart(
                          sourceIndex: entries[nextIndex].sourceIndex, from: preparedKeyboard, expected: expected
                      )
                else {
                    return PIDTargetedActionResult(
                        outcomes: outcomes, lastAcknowledgedAction: acknowledged, error: nil,
                        cooperativeError: entry.sourceIndex == entries.last?.sourceIndex ? nil : .observationRequired
                    )
                }
                logActionRejected("BOUND-FIELD-CONTINUE index=\(entries[nextIndex].sourceIndex)")
                // The checkpoint is resolved, so it is no longer where this batch stops. Only the
                // final outcome may carry an observation checkpoint on the wire.
                if let last = outcomes.last, last.index == entry.sourceIndex {
                    outcomes[outcomes.count - 1] = ActionOutcome(
                        index: last.index, ok: last.ok, error: last.error,
                        effectVerification: last.effectVerification, inputDiagnostics: last.inputDiagnostics
                    )
                }
            }
            if entry.backend != .wait { priorNonWaitInputMayHaveStarted = true }
        }
        return PIDTargetedActionResult(
            outcomes: outcomes,
            lastAcknowledgedAction: acknowledged,
            error: nil,
            cooperativeError: nil
        )
    }

    private func observationFailed(_ result: PIDTargetedActionResult) -> Bool {
        if result.cooperativeError == .userActivityPaused { return true }
        return switch result.error {
        case .targetGone?, .targetNotFrontmost?, .staleSnapshot?, .overlayBlocked?, .secureTarget?,
             .secureInputActive?, .keyboardFocusUnverified?, .controlDisabled?,
             .inputFocusRequired?: true
        case nil, .invalidAction?, .permissionDenied?, .outOfBounds?, .actionTimeout?,
             .helperFailed?, .unknownOutcome?, .accessibilityActionRefused?, .observationRequired?,
             .textMatchNotFound?, .textMatchAmbiguous?, .textRangeUnsupported?, .textSelectionRequired?, .textInputSourceUnverified?, .textCompositionActive?,
             .saveDestinationUnverified?, .saveDestinationMismatch?, .saveExtensionUnverified?, .saveDestinationExists?: false
        }
    }

    private func preflight(expected: ActionGuard, entries: [PlannedDispatchEntry]) throws {
        guard expected.interactionMode == .foregroundTakeover,
              entries.count <= maximumNativeActions,
              entries.map(\.sourceIndex) == Array(entries.indices)
        else { throw ActionExecutionError.invalidAction }
        if pointerOnlyPreflightState != nil {
            guard entries.count == 1, let entry = entries.first,
                  entry.backend == .foregroundPointer, entry.actionClass == .click,
                  entry.source.kind == .click, entry.source.x != nil, entry.source.y != nil,
                  entry.source.elementRef == nil, entry.source.targetElementRef == nil,
                  entry.source.modifiers.isEmpty
            else { throw ActionExecutionError.invalidAction }
        }
        for entry in entries {
            switch entry.backend {
            case .axOpen:
                throw ActionExecutionError.invalidAction
            case .axPress:
                guard entry.actionClass == .press,
                      entry.resolved?.method == .accessibilityPress,
                      entry.resolved?.element != nil
                else { throw ActionExecutionError.staleSnapshot }
            case .axIncrement:
                guard entry.actionClass == .scroll,
                      entry.resolved?.method == .accessibilityIncrement,
                      entry.resolved?.element != nil
                else { throw ActionExecutionError.staleSnapshot }
            case .axDecrement:
                guard entry.actionClass == .scroll,
                      entry.resolved?.method == .accessibilityDecrement,
                      entry.resolved?.element != nil
                else { throw ActionExecutionError.staleSnapshot }
            case .axSelectedText:
                guard entry.actionClass == .text,
                      entry.resolved?.method == .accessibilityText,
                      entry.resolved?.element != nil
                else { throw ActionExecutionError.staleSnapshot }
            case .wait:
                guard entry.actionClass == nil,
                      entry.resolved?.method == .wait,
                      let duration = entry.source.durationMS,
                      duration >= 0,
                      duration <= maximumNativeWaitMilliseconds
                else { throw ActionExecutionError.invalidAction }
            case .pidPointer, .foregroundPointer:
                guard entry.resolved == nil,
                      let actionClass = entry.actionClass,
                      [.click, .doubleClick, .scroll, .drag].contains(actionClass)
                else { throw ActionExecutionError.invalidAction }
            case .foregroundKeyboard:
                guard entry.resolved == nil,
                      entry.actionClass == .text,
                      entry.source.kind == .type ||
                        (entry.source.kind == .keypress && ApprovedKeyChord(action: entry.source) != nil)
                else { throw ActionExecutionError.invalidAction }
            case .pidKeyboard:
                guard entry.resolved == nil,
                      entry.actionClass == .text,
                      entry.source.kind == .keypress && ApprovedKeyChord(action: entry.source) != nil
                else { throw ActionExecutionError.invalidAction }
            }
        }
        let current = try pointerOnlyPreflightState?() ?? performer.currentTargetState()
        guard current.pid == expected.pid else { throw ActionExecutionError.targetNotFrontmost }
        if current.windowID != expected.windowID
            || current.axIdentity != expected.axIdentity
            || current.bounds != expected.bounds
            || current.focusedAXIdentity != expected.focusedAXIdentity
            || current.focusedAXBounds != expected.focusedAXBounds
            || current.focusedRootPreference != expected.focusedRootPreference {
            logActionRejected(
                "PREFLIGHT-STALE winID=\(current.windowID == expected.windowID)"
                + " axId=\(current.axIdentity == expected.axIdentity)"
                + " bounds=\(current.bounds == expected.bounds)"
                + " fAXId=\(current.focusedAXIdentity == expected.focusedAXIdentity)"
                + " fAXB=\(current.focusedAXBounds == expected.focusedAXBounds)"
                + " fRoot=\(current.focusedRootPreference == expected.focusedRootPreference)"
            )
            throw ActionExecutionError.staleSnapshot
        }
    }

    private func executeResolved(
        _ entry: PlannedDispatchEntry,
        expected: ActionGuard,
        lease: UserActivitySessionLease,
        deadline: TimeInterval
    ) -> PIDTargetedActionResult {
        guard var action = entry.resolved else { return stopped(error: .invalidAction) }
        do {
            var performance: ActionPerformance?
            let effectProbe = effects.makeProbe(entry,
                currentElement: entry.resolved?.verifiedElement,
                deadline: min(deadline, now() + 0.2))
            do {
                if entry.backend == .wait {
                    let until = now() + Double(entry.source.durationMS ?? 0) / 1000
                    guard until <= deadline else { throw ActionExecutionError.actionTimeout }
                    while now() < until {
                        try activity.assertNotPaused(lease: lease)
                        waitSleeper(min(0.02, max(0, until - now())))
                    }
                    try activity.assertNotPaused(lease: lease)
                    guard now() <= deadline else { throw ActionExecutionError.actionTimeout }
                    // A wait never posts input: preserve the performer observation hook,
                    // but perform only a zero-duration wait outside the event gate.
                    action = ResolvedAction(source: .wait(durationMS: 0), method: .wait,
                        screenPoint: nil, endScreenPoint: nil, element: nil)
                    performance = try performer.perform(action)
                } else {
                    try activity.performPIDEvent(
                        lease: lease,
                        validate: {
                            try self.preflightFreshAXScroll(entry, expected: expected, includePress: effectProbe != nil)
                            guard self.now() <= deadline else { throw ActionExecutionError.actionTimeout }
                        },
                        mutation: {
                            func validateMutation() throws {
                                try self.activity.assertNotPaused(lease: lease)
                                guard self.now() <= deadline else { throw ActionExecutionError.actionTimeout }
                            }
                            if action.source.isReplacement {
                                performance = try self.performer.performReplacement(action, validateMutation: validateMutation)
                            } else {
                                performance = try self.performer.perform(action, validateMutation: validateMutation)
                            }
                        }
                    )
                }
            } catch let error as ActionExecutionError {
                return PIDTargetedActionResult(
                    outcomes: [ActionOutcome(index: entry.sourceIndex, ok: false, error: error)],
                    lastAcknowledgedAction: -1,
                    error: error,
                    cooperativeError: nil
                )
            }
            guard let performance else { return stopped(error: .helperFailed) }
            do {
                try activity.assertNotPaused(lease: lease)
            } catch is UserActivityMonitoringError {
                let error = performance.inputStarted ? ActionExecutionError.unknownOutcome : nil
                return PIDTargetedActionResult(
                    outcomes: [ActionOutcome(index: entry.sourceIndex, ok: false, error: error)],
                    lastAcknowledgedAction: -1,
                    error: error,
                    cooperativeError: .userActivityPaused
                )
            }
            return PIDTargetedActionResult(
                outcomes: [ActionOutcome(index: entry.sourceIndex, ok: true, error: nil,
                    effectVerification: performance.effectVerification ?? effectProbe.map { effects.verify($0) },
                    observationRequired: performance.observationRequired)],
                lastAcknowledgedAction: entry.sourceIndex,
                error: nil,
                cooperativeError: nil
            )
        } catch is UserActivityMonitoringError {
            return stopped(cooperativeError: .userActivityPaused)
        } catch let failure as ActionPerformFailure {
            if entry.source.isReplacement {
                do { try activity.assertNotPaused(lease: lease) }
                catch {
                    let error: ActionExecutionError? = failure.inputStarted ? .unknownOutcome : nil
                    return PIDTargetedActionResult(
                        outcomes: [ActionOutcome(index: entry.sourceIndex, ok: false, error: error, axErrorRaw: failure.axErrorRaw)],
                        lastAcknowledgedAction: -1, error: error, cooperativeError: .userActivityPaused
                    )
                }
            }
            let reported = failure.inputStarted ? ActionExecutionError.unknownOutcome : failure.error
            return PIDTargetedActionResult(
                outcomes: [ActionOutcome(index: entry.sourceIndex, ok: false, error: reported, axErrorRaw: failure.axErrorRaw)],
                lastAcknowledgedAction: -1,
                error: reported,
                cooperativeError: nil
            )
        } catch {
            return PIDTargetedActionResult(
                outcomes: [ActionOutcome(index: entry.sourceIndex, ok: false, error: .unknownOutcome)],
                lastAcknowledgedAction: -1,
                error: .unknownOutcome,
                cooperativeError: nil
            )
        }
    }

    private func preflightFreshAXScroll(
        _ entry: PlannedDispatchEntry,
        expected: ActionGuard,
        includePress: Bool = false
    ) throws {
        let requiredAction: String
        switch entry.backend {
        case .axPress:
            guard includePress else { return }
            requiredAction = kAXPressAction as String
        case .axIncrement:
            requiredAction = kAXIncrementAction as String
        case .axDecrement:
            requiredAction = kAXDecrementAction as String
        case .axOpen, .axSelectedText, .pidPointer, .foregroundPointer, .pidKeyboard, .foregroundKeyboard, .wait:
            return
        }
        guard let reference = entry.source.elementRef,
              let resolvedElement = entry.resolved?.element,
              let plannedElement = entry.resolved?.verifiedElement,
              let current = performer.element(reference: reference, snapshotID: expected.snapshotID),
              let currentElement = current.element,
              CFEqual(resolvedElement, currentElement),
              current.identityToken == plannedElement.identityToken,
              current.bounds == plannedElement.bounds,
              current.enabled == true,
              current.actionNames.completeNames?.contains(requiredAction) == true
        else { throw ActionExecutionError.staleSnapshot }
    }

    private func stopped(
        error: ActionExecutionError? = nil,
        cooperativeError: CooperativeErrorCode? = nil
    ) -> PIDTargetedActionResult {
        PIDTargetedActionResult(
            outcomes: [],
            lastAcknowledgedAction: -1,
            error: error,
            cooperativeError: cooperativeError
        )
    }
}

private func exactTarget(_ lhs: WindowTarget, _ rhs: WindowTarget) -> Bool {
    sameTargetIdentity(lhs, rhs) && lhs.interactionMode == rhs.interactionMode
}

private func sameAttachedLoanSheet(_ sheet: WindowTarget, _ parent: WindowTarget) -> Bool {
    guard sheet.pid == parent.pid, sheet.windowID != parent.windowID,
          let child = sheet.axElement, let expectedParent = parent.axElement,
          attachedSheetRoot(child, pid: sheet.pid) != nil,
          let liveParent = observedAXParent(child), CFEqual(liveParent, expectedParent),
          observedAXWindowID(liveParent) == parent.windowID
    else { return false }
    return true
}

/// An exceptional authority for one coordinate click on an exact popup. The
/// plan and the retained AX window must both prove this narrow shape before
/// activation, preflight, or event delivery may use popup pointer validation.
func popupPointerClickPoint(_ authority: ForegroundTakeoverPlanAuthority) -> CGPoint? {
    // Ordinary plans leave by their sealed shape before any AX or CG query.
    guard popupPointerPlanClickPoint(authority) != nil,
          let retained = authority.target.axElement else { return nil }
    let role = AXNodeReader.stringAttribute(retained, kAXRoleAttribute)
    let subrole = AXNodeReader.stringAttribute(retained, kAXSubroleAttribute)
    guard role.status == .complete, subrole.status == .complete,
          role.value == "AXWindow", subrole.value == "AXDialog",
          let windows = systemVisibleWindowInventory()
    else { return nil }
    return popupPointerClickPoint(
        authority, role: role.value, subrole: subrole.value,
        visibleWindows: windows
    )
}

func popupPointerClickPoint(
    _ authority: ForegroundTakeoverPlanAuthority,
    role: String?, subrole: String?, visibleWindows: [VisibleWindowRecord],
    diagnostic: (String) -> Void = logActionRejected
) -> CGPoint? {
    guard let point = popupPointerPlanClickPoint(authority),
          role == "AXWindow", subrole == "AXDialog"
    else { return nil }
    let candidates = visibleWindows.filter { $0.windowID == authority.target.windowID }
    // A layer-0 dialog is an ordinary window. It never enters the popup-only
    // path and should not generate popup-gate diagnostics.
    guard candidates.count == 1, let selected = candidates.first,
          selected.pid == authority.target.pid, selected.layer > 0 else { return nil }
    guard popupPointerHasLayeredShape(authority.target, visibleWindows: visibleWindows) else {
        diagnostic(
            "POPUP-POINTER-GATE-FAIL stage=popup_shape pid=\(authority.target.pid)"
                + " windowID=\(authority.target.windowID)"
        )
        return nil
    }
    return point
}

private func popupPointerPlanClickPoint(_ authority: ForegroundTakeoverPlanAuthority) -> CGPoint? {
    let target = authority.target
    let guardValue = authority.guardValue
    let plan = authority.plan
    // begin receives the retained background snapshot target; the coordinator
    // promotes that same identity to foreground only after activation.
    guard guardValue.interactionMode == .foregroundTakeover,
          plan.interactionMode == .foregroundTakeover, plan.requiresTakeover,
          plan.cooperativeError == nil, plan.matches(actions: authority.actions),
          plan.backends == [.foregroundPointer], plan.actionClasses == [.click],
          authority.actions.count == 1, let action = authority.actions.first,
          action.kind == .click, action.elementRef == nil, action.targetElementRef == nil,
          action.elementIndex == nil, action.modifiers.isEmpty,
          action.endX == nil, action.endY == nil, action.text == nil, action.key == nil,
          action.deltaX == nil, action.deltaY == nil, action.durationMS == nil,
          action.checked == nil, !action.isReplacement,
          guardMatchesExactTarget(guardValue, target),
          sameSnapshotIdentity(authority.snapshotGuard, guardValue),
          guardValue.focusedRootPreference == .selectedWindow,
          let retained = target.axElement, let identity = target.axIdentity,
          CFHash(retained) == identity,
          let x = action.x, let y = action.y, x.isFinite, y.isFinite,
          x > 0, y > 0, x < target.bounds.width, y < target.bounds.height
    else { return nil }
    return CGPoint(x: target.bounds.minX + x, y: target.bounds.minY + y)
}

/// A layer-0 AXDialog follows ordinary activation. Pointer-only activation
/// requires a raised popup with a larger same-app parent behind it. Covering
/// windows remain subject to the live pixel and exact AX hit proof.
func popupPointerHasLayeredShape(
    _ target: WindowTarget, visibleWindows: [VisibleWindowRecord]
) -> Bool {
    let selectedMatches = visibleWindows.filter { $0.windowID == target.windowID }
    guard selectedMatches.count == 1, let selected = selectedMatches.first,
          selected.pid == target.pid, selected.bounds == target.bounds,
          selected.layer > 0, selected.alpha >= 0.99,
          selected.zOrder >= 0, selected.zOrder != .max else { return false }
    return visibleWindows.contains { parent in
        parent.windowID != selected.windowID && parent.pid == target.pid &&
            parent.alpha >= 0.99 && parent.zOrder >= 0 && parent.zOrder != .max &&
            parent.bounds.width > selected.bounds.width &&
            parent.bounds.height > selected.bounds.height &&
            parent.bounds.contains(selected.bounds) &&
            windowIsProvablyBehind(
                candidateLayer: parent.layer, candidateOrder: parent.zOrder,
                selectedLayer: selected.layer, selectedOrder: selected.zOrder
            )
    }
}

/// Recheck the consumed dispatcher entry before a popup is allowed to use a
/// state read that does not depend on the parent's AX key-window status.
func popupPointerClickEntriesMatch(
    plan: DispatchPlan,
    actions: [NativeAction],
    expected: ActionGuard,
    entries: [PlannedDispatchEntry]
) -> Bool {
    guard plan.interactionMode == .foregroundTakeover, plan.requiresTakeover,
          plan.cooperativeError == nil, plan.matches(actions: actions),
          plan.backends == [.foregroundPointer], plan.actionClasses == [.click],
          actions.count == 1, let action = actions.first,
          action.kind == .click, action.elementRef == nil, action.targetElementRef == nil,
          action.elementIndex == nil, action.modifiers.isEmpty,
          action.endX == nil, action.endY == nil, action.text == nil, action.key == nil,
          action.deltaX == nil, action.deltaY == nil, action.durationMS == nil,
          action.checked == nil, !action.isReplacement,
          let x = action.x, let y = action.y, x.isFinite, y.isFinite,
          x > 0, y > 0, x < expected.bounds.width, y < expected.bounds.height,
          entries.count == 1, let entry = entries.first,
          entry.sourceIndex == 0, entry.source == action,
          entry.backend == .foregroundPointer, entry.actionClass == .click,
          entry.resolved == nil, entry.targetKeyboardFocus == nil,
          let region = entry.pointerSafeRegion,
          region.reference == foregroundWindowRegionReference,
          region.identityToken == expected.snapshotID,
          region.bounds == CGRect(origin: .zero, size: expected.bounds.size)
    else { return false }
    return true
}

func popupPointerSealedState(_ guardValue: ActionGuard) -> ActionTargetState {
    ActionTargetState(
        pid: guardValue.pid, windowID: guardValue.windowID, bounds: guardValue.bounds,
        axIdentity: guardValue.axIdentity,
        focusedAXIdentity: guardValue.focusedAXIdentity,
        focusedAXBounds: guardValue.focusedAXBounds,
        focusedRootPreference: guardValue.focusedRootPreference,
        keyboardFocus: guardValue.keyboardFocus
    )
}

private func sameTargetIdentity(_ lhs: WindowTarget, _ rhs: WindowTarget) -> Bool {
    lhs.appRef == rhs.appRef && lhs.windowRef == rhs.windowRef &&
        lhs.pid == rhs.pid && lhs.windowID == rhs.windowID &&
        lhs.bounds == rhs.bounds && lhs.axIdentity == rhs.axIdentity
}

private func guardMatchesExactTarget(_ guardValue: ActionGuard, _ target: WindowTarget) -> Bool {
    guardValue.pid == target.pid &&
        guardValue.windowID == target.windowID &&
        guardValue.bounds == target.bounds &&
        guardValue.axIdentity == target.axIdentity
}

private func foregroundAuthorityMatchesExactTarget(_ authority: ForegroundTakeoverPlanAuthority) -> Bool {
    authority.plan.interactionMode == .foregroundTakeover &&
        authority.guardValue.interactionMode == .foregroundTakeover &&
        authority.target.interactionMode == .foregroundTakeover &&
        guardMatchesExactTarget(authority.guardValue, authority.target) &&
        sameSnapshotIdentity(authority.snapshotGuard, authority.guardValue)
}

private func sameSnapshotAuthority(_ lhs: ActionGuard, _ rhs: ActionGuard) -> Bool {
    sameSnapshotIdentity(lhs, rhs) && lhs.keyboardFocus == rhs.keyboardFocus
}

private func sameSnapshotIdentity(_ lhs: ActionGuard, _ rhs: ActionGuard) -> Bool {
    lhs.pid == rhs.pid && lhs.windowID == rhs.windowID &&
        lhs.bounds == rhs.bounds && lhs.axIdentity == rhs.axIdentity &&
        lhs.focusedAXIdentity == rhs.focusedAXIdentity &&
        lhs.focusedAXBounds == rhs.focusedAXBounds &&
        lhs.focusedRootPreference == rhs.focusedRootPreference &&
        lhs.snapshotID == rhs.snapshotID
}

private func initialCursorPoint(actions: [NativeAction], target: WindowTarget) throws -> CGPoint {
    if let action = actions.first(where: { $0.x != nil && $0.y != nil }),
       let x = action.x, let y = action.y
    {
        guard x.isFinite, y.isFinite,
              x >= 0, y >= 0,
              x < target.bounds.width, y < target.bounds.height
        else { throw TakeoverError.authorityMismatch }
        return CGPoint(x: target.bounds.minX + x, y: target.bounds.minY + y)
    }
    return CGPoint(x: target.bounds.midX, y: target.bounds.midY)
}

final class CursorPIDTargetedInputPoster: PIDTargetedInputPosting {
    private let base: any PIDTargetedInputPosting
    private let cursor: any VirtualCursorPresenting

    init(
        base: any PIDTargetedInputPosting = CGPIDTargetedInputPoster(),
        cursor: any VirtualCursorPresenting
    ) {
        self.base = base
        self.cursor = cursor
    }

    func preflight(targetPID: pid_t, marker: UInt64) -> Bool {
        base.preflight(targetPID: targetPID, marker: marker)
    }

    func post(_ event: SyntheticInputEvent, to targetPID: pid_t, marker: UInt64) throws {
        try post(event, to: targetPID, marker: marker, deadline: .infinity)
    }

    func post(_ event: SyntheticInputEvent, to targetPID: pid_t, marker: UInt64, deadline: TimeInterval) throws {
        if let point = event.takeoverPoint {
            switch event {
            case .mouseDown:
                try cursor.click(at: point)
            default:
                try cursor.move(to: point)
            }
        }
        try base.post(event, to: targetPID, marker: marker, deadline: deadline)
    }
}

private extension SyntheticInputEvent {
    var takeoverPoint: CGPoint? {
        switch self {
        case let .mouseDown(point, _, _), let .mouseUp(point, _, _), let .mouseDragged(point), let .scroll(point, _, _): point
        case .unicodeKeyDown, .unicodeKeyUp, .virtualKeyDown, .virtualKeyUp: nil
        }
    }
}
