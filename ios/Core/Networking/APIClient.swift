import Auth
import Foundation

/// Calls the backend's /api with the current Supabase access token.
struct APIClient {
    let baseURL: URL
    let session: URLSession
    let auth: AuthClient

    func perform<T: Decodable>(_ endpoint: Endpoint, as: T.Type) async throws -> T {
        let data = try await performData(endpoint)
        do {
            return try JSONDecoder.api().decode(T.self, from: data)
        } catch {
            throw APIError.decoding(String(describing: error))
        }
    }

    func perform(_ endpoint: Endpoint) async throws {
        _ = try await performData(endpoint)
    }

    private func performData(_ endpoint: Endpoint) async throws -> Data {
        var req = endpoint.urlRequest(baseURL: baseURL)
        // `session` refreshes an expired token before returning it.
        if let token = try? await auth.session.accessToken {
            req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }

        let (data, response) = try await send(req)
        guard let http = response as? HTTPURLResponse else {
            throw APIError.unknown("Bad response")
        }
        if http.statusCode == 401 {
            // The session is dead. Signing out locally sends AuthModel to the
            // signed-out state, so RootView shows the login screen.
            try? await auth.signOut(scope: .local)
            throw APIError.unauthorized
        }
        if (200..<300).contains(http.statusCode) {
            return data
        }
        throw APIError.server(status: http.statusCode, detail: extractDetail(from: data))
    }

    private func extractDetail(from data: Data) -> String? {
        if let dict = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let detail = dict["detail"] as? String {
            return detail
        }
        return nil
    }

    private func send(_ req: URLRequest) async throws -> (Data, URLResponse) {
        do {
            return try await session.data(for: req)
        } catch let err as URLError {
            throw APIError.transport(err)
        } catch {
            throw APIError.unknown(error.localizedDescription)
        }
    }
}
