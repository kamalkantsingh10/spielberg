import Foundation
import Security

/// The node's persistent identity (AD-12): a lower-case UUIDv4 `node_id` and a
/// user-set `label`, both kept in the Keychain so they survive reinstall and the
/// weekly re-sign.
enum Identity {
    /// First-launch label, from the model so two phones never share one by
    /// default (clip files are named after it). Unknown models get `iphone`.
    static var defaultLabel: String { defaultLabel(forModel: Capabilities.machineModel()) }

    /// The label every phone got before defaults came from the model.
    static let legacyDefaultLabel = "iphone17"

    static func defaultLabel(forModel model: String) -> String {
        let known: [String: String] = [
            "iPhone12,1": "iphone11", "iPhone12,3": "iphone11pro", "iPhone12,5": "iphone11promax",
            "iPhone18,1": "iphone17pro",
        ]
        return known[model] ?? "iphone"
    }
    /// Same pattern as `protocol/messages/hello.schema.json`.
    static let labelPattern = "^[a-z0-9][a-z0-9_-]{0,31}$"

    private static let service = "com.backyardbotics.spielberg.identity"
    private static let nodeIDAccount = "node_id"
    private static let labelAccount = "label"

    /// Get-or-create the node id. A new id is made only when none is stored
    /// (errSecItemNotFound); any other Keychain read error returns no id, so a
    /// transient failure never replaces the persisted one. `error` is set when
    /// the id could not be read or saved.
    static func loadNodeID() -> (id: String?, error: String?) {
        switch read(nodeIDAccount) {
        case let .found(existing) where isValidNodeID(existing):
            return (existing, nil)
        case let .failed(status):
            return (nil, "identity not read: \(status)")
        case .found, .notFound:
            let fresh = UUID().uuidString.lowercased()
            let status = write(fresh, account: nodeIDAccount)
            return (fresh, status == errSecSuccess ? nil : "identity not saved: \(status)")
        }
    }

    /// Get-or-create the label (defaults to `iphone17`). On a read error the
    /// default is used without overwriting what is stored.
    static var label: String {
        switch read(labelAccount) {
        case let .found(existing) where existing == legacyDefaultLabel && !Capabilities.machineModel().hasPrefix("iPhone18,"):
            // One-time migration: every phone used to default to "iphone17". Keep it on
            // the 17 (its clips already carry it); give any other model its own name.
            write(defaultLabel, account: labelAccount)
            return defaultLabel
        case let .found(existing) where isValidLabel(existing):
            return existing
        case .failed:
            return defaultLabel
        case .found, .notFound:
            write(defaultLabel, account: labelAccount)
            return defaultLabel
        }
    }

    /// Trims whitespace and newlines and lower-cases, e.g. " iPhone17\n" → "iphone17".
    static func normalizeLabel(_ value: String) -> String {
        value.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    }

    static func isValidLabel(_ value: String) -> Bool {
        value.range(of: labelPattern, options: .regularExpression) != nil
    }

    /// Stores an already-normalized label. Returns an error message when the
    /// value is rejected or cannot be saved.
    @discardableResult
    static func setLabel(_ value: String) -> String? {
        guard isValidLabel(value) else {
            return "Label must be 1–32 of a-z, 0-9, _ or -, starting with a letter or digit"
        }
        let status = write(value, account: labelAccount)
        return status == errSecSuccess ? nil : "label not saved: \(status)"
    }

    private static func isValidNodeID(_ value: String) -> Bool {
        value.range(of: "^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
                    options: .regularExpression) != nil
    }

    // MARK: Keychain (generic password)

    private static func baseQuery(_ account: String) -> [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
    }

    private enum ReadResult {
        case found(String)
        case notFound
        case failed(OSStatus)
    }

    private static func read(_ account: String) -> ReadResult {
        var query = baseQuery(account)
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: AnyObject?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecItemNotFound { return .notFound }
        guard status == errSecSuccess else { return .failed(status) }
        guard let data = result as? Data, let value = String(data: data, encoding: .utf8) else {
            return .found("") // unreadable contents: treated as invalid and replaced
        }
        return .found(value)
    }

    @discardableResult
    private static func write(_ value: String, account: String) -> OSStatus {
        let data = Data(value.utf8)
        let update: [String: Any] = [kSecValueData as String: data]
        let status = SecItemUpdate(baseQuery(account) as CFDictionary, update as CFDictionary)
        guard status == errSecItemNotFound else { return status }
        var add = baseQuery(account)
        add[kSecValueData as String] = data
        // Readable after first unlock, never synced to iCloud or other devices.
        add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        return SecItemAdd(add as CFDictionary, nil)
    }
}
