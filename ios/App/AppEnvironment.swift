import Auth
import Foundation
import Observation

@MainActor
@Observable
final class AppEnvironment {
    let auth: AuthModel
    let api: APIClient
    let biometric: BiometricController
    let push: PushNotificationsController

    init() {
        let config = URLSessionConfiguration.default
        config.timeoutIntervalForRequest = 90
        let session = URLSession(configuration: config)

        // Values come from Config/<configuration>.xcconfig through Info.plist.
        // All three are public: they ship inside the app.
        let authClient = AuthClient(
            url: Self.url("SUPABASE_URL").appending(path: "auth/v1"),
            headers: ["apikey": Self.string("SUPABASE_PUBLISHABLE_KEY")],
            localStorage: KeychainLocalStorage(),
            logger: nil
        )
        self.auth = AuthModel(client: authClient)
        self.api = APIClient(
            baseURL: Self.url("API_BASE_URL").appending(path: "api"),
            session: session,
            auth: authClient
        )
        self.biometric = BiometricController()
        self.push = PushNotificationsController()
        self.push.configure(api: self.api)
    }

    private static func string(_ key: String) -> String {
        let value = (Bundle.main.object(forInfoDictionaryKey: key) as? String ?? "")
            .trimmingCharacters(in: .whitespaces)
        guard !value.isEmpty else { fatalError("\(key) is missing from the xcconfig.") }
        return value
    }

    private static func url(_ key: String) -> URL {
        guard let url = URL(string: string(key)), url.scheme != nil, url.host != nil else {
            fatalError("\(key) isn't a valid URL.")
        }
        return url
    }
}
