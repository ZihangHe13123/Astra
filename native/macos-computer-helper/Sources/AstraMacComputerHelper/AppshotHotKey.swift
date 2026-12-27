import Carbon
import Foundation
import AstraAppshotCore

public final class AppshotHotKeyToken {
  public let chord: AppshotChord
  private let cancellation: () -> Void
  private let available: () -> Bool
  private let lock = NSLock()
  private var cancelled = false

  public convenience init(chord: AppshotChord, cancellation: @escaping () -> Void) {
    self.init(chord: chord, available: { true }, cancellation: cancellation)
  }

  fileprivate init(chord: AppshotChord, available: @escaping () -> Bool, cancellation: @escaping () -> Void) {
    self.chord = chord
    self.available = available
    self.cancellation = cancellation
  }

  var isRegistered: Bool {
    lock.lock()
    defer { lock.unlock() }
    return !cancelled && available()
  }

  deinit { cancel() }

  public func cancel() {
    lock.lock()
    guard !cancelled else {
      lock.unlock()
      return
    }
    cancelled = true
    lock.unlock()
    cancellation()
  }
}

/// Schedule capture work and invoke completion exactly when that transaction terminates.
/// The Carbon callback must return promptly; completion can arrive asynchronously.
public typealias AppshotCaptureHandler = (@escaping () -> Void) -> Void

public protocol AppshotHotKeyRegistering: AnyObject {
  func register(_ chord: AppshotChord, handler: @escaping AppshotCaptureHandler) throws
    -> AppshotHotKeyToken
  func registerSavedShortcut(_ chord: AppshotChord, handler: @escaping AppshotCaptureHandler) throws
    -> AppshotHotKeyToken
  func unregister(_ token: AppshotHotKeyToken)
}

public extension AppshotHotKeyRegistering {
  func registerSavedShortcut(_ chord: AppshotChord, handler: @escaping AppshotCaptureHandler) throws
    -> AppshotHotKeyToken
  {
    try register(chord, handler: handler)
  }
}

public final class AppshotHotKeyTriggerGate {
  private let lock = NSLock()
  private var held: Set<UInt32> = []
  private var captureInFlight = false

  public init() {}

  public func beginPress(isRepeat: Bool, identifier: UInt32 = 0) -> Bool {
    lock.lock()
    defer { lock.unlock() }
    let wasHeld = !held.insert(identifier).inserted
    guard !isRepeat, !wasHeld, !captureInFlight else { return false }
    captureInFlight = true
    return true
  }

  public func release(identifier: UInt32 = 0) {
    lock.lock()
    held.remove(identifier)
    lock.unlock()
  }

  public func captureFinished() {
    lock.lock()
    captureInFlight = false
    lock.unlock()
  }
}

/// Single-use completion prevents a delayed duplicate from finishing a newer capture.
private final class AppshotCaptureCompletion {
  private let lock = NSLock()
  private var gate: AppshotHotKeyTriggerGate?

  init(gate: AppshotHotKeyTriggerGate) { self.gate = gate }

  func finish() {
    lock.lock()
    defer { lock.unlock() }
    gate?.captureFinished()
    gate = nil
  }
}

protocol AppshotCarbonAPI: AnyObject {
  func install(
    handler: EventHandlerUPP, context: UnsafeMutableRawPointer,
    reference: inout EventHandlerRef?
  ) -> OSStatus
  func register(
    chord: AppshotChord, keyCode: UInt32, identifier: UInt32,
    reference: inout EventHotKeyRef?
  ) -> OSStatus
  func unregister(_ reference: EventHotKeyRef)
  func removeHandler(_ reference: EventHandlerRef)
}

private final class SystemAppshotCarbonAPI: AppshotCarbonAPI {
  func install(
    handler: EventHandlerUPP, context: UnsafeMutableRawPointer,
    reference: inout EventHandlerRef?
  ) -> OSStatus {
    var specifications = [
      EventTypeSpec(
        eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed)),
      EventTypeSpec(
        eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyReleased)),
    ]
    return InstallEventHandler(
      GetApplicationEventTarget(), handler, specifications.count,
      &specifications, context, &reference)
  }

  func register(
    chord: AppshotChord, keyCode: UInt32, identifier: UInt32,
    reference: inout EventHotKeyRef?
  ) -> OSStatus {
    RegisterEventHotKey(
      keyCode, chord.carbonModifiers,
      EventHotKeyID(signature: CarbonAppshotHotKeyRegistrar.signature, id: identifier),
      GetApplicationEventTarget(), OptionBits(kEventHotKeyExclusive), &reference)
  }

  func unregister(_ reference: EventHotKeyRef) { UnregisterEventHotKey(reference) }
  func removeHandler(_ reference: EventHandlerRef) { RemoveEventHandler(reference) }
}

public final class CarbonAppshotHotKeyRegistrar: AppshotHotKeyRegistering {
  fileprivate static let signature: OSType = 0x4150_5348  // APSH
  private static let shared = CarbonHotKeyEventRouter(api: SystemAppshotCarbonAPI())
  private let router: CarbonHotKeyEventRouter
  private let keyboardLayout: KeyboardLayout.Reader
  private let observe: (@escaping () -> Void) -> (() -> Void)

  public init() {
    router = Self.shared
    keyboardLayout = KeyboardLayout.current
    observe = { refresh in
      let center = DistributedNotificationCenter.default()
      let token = center.addObserver(
        forName: Notification.Name(kTISNotifySelectedKeyboardInputSourceChanged as String),
        object: nil, queue: .main
      ) { _ in
        // Leave the TIS notification callback before refreshing the read gate.
        DispatchQueue.main.async { refresh() }
      }
      return { center.removeObserver(token) }
    }
  }

  init(api: AppshotCarbonAPI, keyboardLayout: @escaping KeyboardLayout.Reader,
       observe: @escaping (@escaping () -> Void) -> (() -> Void) = { _ in {} }) {
    router = CarbonHotKeyEventRouter(api: api)
    self.keyboardLayout = keyboardLayout
    self.observe = observe
  }

  public func register(_ chord: AppshotChord, handler: @escaping AppshotCaptureHandler) throws
    -> AppshotHotKeyToken
  {
    try register(chord, waitForLayout: false, handler: handler)
  }

  public func registerSavedShortcut(_ chord: AppshotChord, handler: @escaping AppshotCaptureHandler) throws
    -> AppshotHotKeyToken
  {
    try register(chord, waitForLayout: true, handler: handler)
  }

  private func register(_ chord: AppshotChord, waitForLayout: Bool, handler: @escaping AppshotCaptureHandler) throws
    -> AppshotHotKeyToken
  {
    let binding = AppshotLayoutBinding(chord, router: router, read: keyboardLayout, handler: handler)
    let stop = observe { [weak binding] in try? binding?.refresh() }
    do {
      try binding.refresh(waitForLayout: waitForLayout)
    } catch {
      stop()
      binding.cancel()
      throw error
    }
    return AppshotHotKeyToken(chord: chord, available: { binding.isRegistered }) {
      stop()
      binding.cancel()
    }
  }

  public func unregister(_ token: AppshotHotKeyToken) { token.cancel() }

  // Deterministic dispatch seam exercises the same path as Carbon, without registration.
  func dispatch(identifier: UInt32, pressed: Bool) {
    router.dispatch(identifier: identifier, pressed: pressed)
  }
}

/// A saved chord names a character. Its Carbon registration names a physical key.
/// Retire the old registration even if no safe replacement is currently available.
private final class AppshotLayoutBinding {
  private let chord: AppshotChord
  private let router: CarbonHotKeyEventRouter
  private let read: KeyboardLayout.Reader
  private let handler: AppshotCaptureHandler
  private let lock = NSLock()
  private var active: AppshotHotKeyToken?
  private var code: UInt32?
  private var cancelled = false

  init(_ chord: AppshotChord, router: CarbonHotKeyEventRouter, read: @escaping KeyboardLayout.Reader,
       handler: @escaping AppshotCaptureHandler) {
    self.chord = chord
    self.router = router
    self.read = read
    self.handler = handler
  }

  var isRegistered: Bool {
    lock.lock()
    defer { lock.unlock() }
    return active != nil && !cancelled
  }

  private func resolve() -> UInt32? {
    read()?.appshotKeyCode(for: chord).map(UInt32.init)
  }

  func refresh(waitForLayout: Bool = false) throws {
    // Reading TIS can run callbacks. Never hold a registration lock across it.
    let mapped = resolve()
    lock.lock()
    defer { lock.unlock() }
    guard !cancelled, active == nil || mapped != code else { return }
    active?.cancel()
    active = nil
    code = nil
    guard let mapped else {
      // A saved shortcut may start dormant. Replacements and explicit
      // enables still require a working registration before persistence.
      if waitForLayout { return }
      throw AppshotError.hotKeyRegistrationFailed
    }
    active = try router.register(chord, keyCode: mapped) { [weak self] finish in
      guard let self, self.isCurrent(mapped) else { finish(); return }
      self.handler(finish)
    }
    code = mapped
  }

  private func isCurrent(_ expected: UInt32) -> Bool {
    guard resolve() == expected else { return false }
    lock.lock()
    defer { lock.unlock() }
    return !cancelled && code == expected
  }

  func cancel() {
    lock.lock()
    cancelled = true
    let prior = active
    active = nil
    lock.unlock()
    prior?.cancel()
  }
}

private final class CarbonHotKeyEventRouter {
  private let api: AppshotCarbonAPI
  private let lock = NSLock()
  private var nextID: UInt32 = 1
  private var entries: [UInt32: AppshotCaptureHandler] = [:]
  private var eventHandler: EventHandlerRef?
  // Process-wide for production: replacing or stopping a token does not end a capture.
  private let gate = AppshotHotKeyTriggerGate()

  init(api: AppshotCarbonAPI) { self.api = api }

  deinit {
    if let eventHandler { api.removeHandler(eventHandler) }
  }

  func register(_ chord: AppshotChord, keyCode: UInt32, handler: @escaping AppshotCaptureHandler) throws
    -> AppshotHotKeyToken
  {
    lock.lock()
    defer { lock.unlock() }
    if eventHandler == nil {
      var installed: EventHandlerRef?
      let result = api.install(
        handler: { _, event, context in
          guard let event, let context else { return OSStatus(eventNotHandledErr) }
          return Unmanaged<CarbonHotKeyEventRouter>.fromOpaque(context).takeUnretainedValue()
            .handle(event)
        }, context: Unmanaged.passUnretained(self).toOpaque(), reference: &installed)
      guard result == noErr, let installed else {
        if let installed { api.removeHandler(installed) }
        throw AppshotError.hotKeyRegistrationFailed
      }
      eventHandler = installed
    }
    guard nextID != 0 else { throw AppshotError.hotKeyRegistrationFailed }
    let identifier = nextID
    nextID &+= 1
    var reference: EventHotKeyRef?
    let result = api.register(chord: chord, keyCode: keyCode, identifier: identifier, reference: &reference)
    if result == eventHotKeyExistsErr { throw AppshotError.shortcutConflict }
    guard result == noErr, let reference else { throw AppshotError.hotKeyRegistrationFailed }
    entries[identifier] = handler
    return AppshotHotKeyToken(chord: chord) { [self] in
      lock.lock()
      entries.removeValue(forKey: identifier)
      gate.release(identifier: identifier)
      lock.unlock()
      api.unregister(reference)
    }
  }

  func dispatch(identifier: UInt32, pressed: Bool) {
    lock.lock()
    guard let handler = entries[identifier] else {
      lock.unlock()
      return
    }
    if !pressed {
      gate.release(identifier: identifier)
      lock.unlock()
      return
    }
    let admitted = gate.beginPress(isRepeat: false, identifier: identifier)
    lock.unlock()
    if admitted {
      let completion = AppshotCaptureCompletion(gate: gate)
      handler { completion.finish() }
    }
  }

  private func handle(_ event: EventRef) -> OSStatus {
    var identifier = EventHotKeyID()
    guard
      GetEventParameter(
        event, EventParamName(kEventParamDirectObject),
        EventParamType(typeEventHotKeyID), nil, MemoryLayout<EventHotKeyID>.size, nil,
        &identifier) == noErr,
      identifier.signature == CarbonAppshotHotKeyRegistrar.signature
    else { return OSStatus(eventNotHandledErr) }
    dispatch(identifier: identifier.id, pressed: GetEventKind(event) == UInt32(kEventHotKeyPressed))
    return noErr
  }
}

public final class AppshotShortcutController {
  private let registrar: AppshotHotKeyRegistering
  private let store: AppshotSettingsStoring
  private var token: AppshotHotKeyToken?
  private var handler: AppshotCaptureHandler?
  public private(set) var settings: AppshotSettings
  var isRegistered: Bool { token?.isRegistered == true }
  public let loadWarning: AppshotSettingsWarning?

  public init(registrar: AppshotHotKeyRegistering, store: AppshotSettingsStoring) throws {
    self.registrar = registrar
    self.store = store
    let result = try store.load()
    settings = result.settings
    loadWarning = result.warning
  }

  public func start(handler: @escaping AppshotCaptureHandler) throws {
    guard token == nil else { return }
    self.handler = handler
    guard settings.enabled else { return }
    token = try registrar.registerSavedShortcut(settings.shortcut, handler: handler)
  }

  deinit { stop() }

  public func stop() {
    if let token { registrar.unregister(token) }
    token = nil
    handler = nil
  }

  public func replace(with chord: AppshotChord) throws {
    guard chord != settings.shortcut else { return }
    let oldSettings = settings
    let oldToken = token
    var newToken: AppshotHotKeyToken?
    if oldSettings.enabled, oldToken != nil, let handler {
      newToken = try registrar.register(chord, handler: handler)
    }
    var updated = oldSettings
    updated.shortcut = chord
    do {
      try store.save(updated)
    } catch {
      if let newToken { registrar.unregister(newToken) }
      throw error
    }
    settings = updated
    token = newToken
    if let oldToken { registrar.unregister(oldToken) }
  }

  public func setEnabled(_ enabled: Bool) throws {
    guard enabled != settings.enabled else { return }
    var updated = settings
    updated.enabled = enabled
    if enabled {
      var newToken: AppshotHotKeyToken?
      if let handler {
        newToken = try registrar.register(settings.shortcut, handler: handler)
      }
      do {
        try store.save(updated)
      } catch {
        if let newToken { registrar.unregister(newToken) }
        throw error
      }
      settings = updated
      token = newToken
    } else {
      try store.save(updated)
      settings = updated
      if let token { registrar.unregister(token) }
      token = nil
    }
  }
}

extension AppshotChord {
  fileprivate var carbonModifiers: UInt32 {
    modifiers.reduce(into: UInt32(0)) { result, modifier in
      switch modifier {
      case .control: result |= UInt32(controlKey)
      case .option: result |= UInt32(optionKey)
      case .shift: result |= UInt32(shiftKey)
      case .command: result |= UInt32(cmdKey)
      }
    }
  }
}
