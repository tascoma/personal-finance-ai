import SwiftUI

struct RootView: View {
    @Environment(AppEnvironment.self) private var env
    @Environment(\.scenePhase) private var scenePhase
    @State private var phase: Phase = .biometric

    enum Phase: Equatable {
        case biometric          // Showing BiometricGateView (only if biometric enabled)
        case ready              // MainTabView or LoginView, depending on auth
    }

    var body: some View {
        Group {
            switch phase {
            case .biometric:
                if env.biometric.isEnabled {
                    BiometricGateView { phase = .ready }
                } else {
                    // Skip the gate entirely if biometric isn't opted in.
                    BootstrappingView()
                        .task { phase = .ready }
                }
            case .ready:
                // AuthModel restores the stored Supabase session at launch.
                switch env.auth.state {
                case .loading:
                    BootstrappingView()
                case .signedOut:
                    LoginView(auth: env.auth)
                case .signedIn:
                    MainTabView()
                }
            }
        }
        .onChange(of: scenePhase) { _, newPhase in
            switch newPhase {
            case .background, .inactive:
                // Re-lock on backgrounding so warm foregrounding re-prompts.
                if env.biometric.isEnabled, env.auth.isAuthenticated {
                    env.biometric.lockIfEnabled()
                    phase = .biometric
                }
            case .active:
                break
            @unknown default:
                break
            }
        }
    }
}

private struct BootstrappingView: View {
    @State private var showSlowHint = false

    var body: some View {
        VStack(spacing: 16) {
            ProgressView()
            if showSlowHint {
                Text("Waking server…")
                    .foregroundStyle(Color.appTextSecondary)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .task {
            try? await Task.sleep(for: .seconds(3))
            showSlowHint = true
        }
    }
}
