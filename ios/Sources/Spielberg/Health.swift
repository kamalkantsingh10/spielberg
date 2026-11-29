import AVFoundation
import Foundation
import UIKit

/// Raw health values for `health.report` (protocol v1.3). The app never judges them
/// (AD-11): the hub compares them with its thresholds and the session's remaining time.
///
/// - battery: `UIDevice` level and state (battery monitoring is switched on here)
/// - free storage: `volumeAvailableCapacityForImportantUsage` of the app's volume
/// - heat: `ProcessInfo.thermalState`
/// - mic route: the current `AVAudioSession` input port name
/// - signing expiry: `ExpirationDate` of `embedded.mobileprovision` (the plist inside the
///   CMS blob), or nil when there is none (App Store / simulator builds)
///
/// `onChange` fires (on the main queue) when the battery, thermal state or audio route changes.
final class HealthMonitor {
    var onChange: (() -> Void)?
    private var tokens: [NSObjectProtocol] = []
    private lazy var signingExpiry: Date? = Self.readSigningExpiry()

    init() {
        UIDevice.current.isBatteryMonitoringEnabled = true
        let center = NotificationCenter.default
        let names: [Notification.Name] = [
            UIDevice.batteryLevelDidChangeNotification,
            UIDevice.batteryStateDidChangeNotification,
            ProcessInfo.thermalStateDidChangeNotification,
            AVAudioSession.routeChangeNotification,
        ]
        tokens = names.map { name in
            center.addObserver(forName: name, object: nil, queue: .main) { [weak self] _ in self?.onChange?() }
        }
    }

    deinit {
        tokens.forEach { NotificationCenter.default.removeObserver($0) }
    }

    /// The `health.report` body (without v and id). Unknown values are null.
    func report() -> [String: Any] {
        let device = UIDevice.current
        var body: [String: Any] = ["type": "health.report"]
        body["battery_pct"] = device.batteryLevel >= 0 ? Double((device.batteryLevel * 100).rounded()) : NSNull()
        switch device.batteryState {
        case .charging, .full: body["charging"] = true
        case .unplugged: body["charging"] = false
        default: body["charging"] = NSNull()
        }
        body["free_bytes"] = Self.freeBytes().map { $0 as Any } ?? NSNull()
        body["thermal_state"] = Self.thermalName(ProcessInfo.processInfo.thermalState) ?? NSNull()
        body["audio_route"] = AVAudioSession.sharedInstance().currentRoute.inputs.first?.portName ?? NSNull()
        if let expiry = signingExpiry {
            let formatter = ISO8601DateFormatter()
            formatter.timeZone = .current
            body["signing_expires_at"] = formatter.string(from: expiry)
        } else {
            body["signing_expires_at"] = NSNull()
        }
        return body
    }

    private static func freeBytes() -> Int64? {
        let url = URL(fileURLWithPath: NSHomeDirectory())
        let values = try? url.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey])
        return values?.volumeAvailableCapacityForImportantUsage
    }

    private static func thermalName(_ state: ProcessInfo.ThermalState) -> String? {
        switch state {
        case .nominal: return "nominal"
        case .fair: return "fair"
        case .serious: return "serious"
        case .critical: return "critical"
        @unknown default: return nil
        }
    }

    /// The provisioning profile is a CMS-signed plist; the XML plist sits inside it as plain text.
    private static func readSigningExpiry() -> Date? {
        guard let path = Bundle.main.path(forResource: "embedded", ofType: "mobileprovision"),
              let data = FileManager.default.contents(atPath: path),
              let start = data.range(of: Data("<?xml".utf8)),
              let end = data.range(of: Data("</plist>".utf8), in: start.lowerBound..<data.endIndex)
        else { return nil }
        let xml = data.subdata(in: start.lowerBound..<end.upperBound)
        guard let plist = try? PropertyListSerialization.propertyList(from: xml, format: nil) as? [String: Any]
        else { return nil }
        return plist["ExpirationDate"] as? Date
    }
}
