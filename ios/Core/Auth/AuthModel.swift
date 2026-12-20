import Auth
import Foundation
import Observation

/// The signed-in state the UI follows. Supabase is used only for signing in:
/// it stores the session in the Keychain and refreshes it itself. All app data
/// goes through our own /api (see APIClient).
@MainActor
@Observable
final class AuthModel {
    enum State { case loading, signedOut, signedIn }

    let client: AuthClient
    private(set) var state: State = .loading
    private(set) var email: String?
    /// Set true after a password sign-in (not a restored session) so the next
    /// view can offer the biometric opt-in once. Consumer must reset to false.
    var pendingBiometricOptIn = false

    var isAuthenticated: Bool { state == .signedIn }

    init(client: AuthClient) {
        self.client = client
    }

    /// Follows Supabase's auth events, including the session restored at launch
    /// and the local sign-out APIClient does on a 401.
    func observe() async {
        for await (_, session) in client.authStateChanges {
            email = session?.user.email
            // Supabase sends several events around a sign-in; only change state when it differs.
            let next: State = session == nil ? .signedOut : .signedIn
            if next != state { state = next }
            if next == .signedOut { pendingBiometricOptIn = false }
        }
    }

    func signIn(email: String, password: String) async throws {
        try await client.signIn(email: email.trimmingCharacters(in: .whitespaces), password: password)
        pendingBiometricOptIn = true
    }

    func signOut() async {
        try? await client.signOut(scope: .local)
    }
}
