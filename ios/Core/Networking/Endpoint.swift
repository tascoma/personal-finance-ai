import Foundation

struct Endpoint {
    let method: String
    let path: String
    let body: Data?

    private init(method: String, path: String, body: Data? = nil) {
        self.method = method
        self.path = path
        self.body = body
    }

    static let periods = Endpoint(method: "GET", path: "/periods")

    static func dashboard(
        year: Int? = nil,
        periodId: UUID? = nil,
        fromPeriodId: UUID? = nil,
        toPeriodId: UUID? = nil
    ) -> Endpoint {
        var query: [String] = []
        if let year { query.append("year=\(year)") }
        if let periodId { query.append("period_id=\(periodId.uuidString.lowercased())") }
        if let from = fromPeriodId { query.append("from_period_id=\(from.uuidString.lowercased())") }
        if let to = toPeriodId { query.append("to_period_id=\(to.uuidString.lowercased())") }
        let suffix = query.isEmpty ? "" : "?\(query.joined(separator: "&"))"
        return Endpoint(method: "GET", path: "/dashboard\(suffix)")
    }

    static let balanceSheet = Endpoint(
        method: "GET", path: "/statements/balance-sheet"
    )

    /// `periodId` takes precedence over `year` — the backend ignores `year` when a
    /// period is supplied, so only ever one of the two is sent.
    private static func statementQuery(periodId: UUID?, year: Int?) -> String {
        if let periodId { return "?period_id=\(periodId.uuidString.lowercased())" }
        if let year { return "?year=\(year)" }
        return ""
    }

    static func incomeStatement(periodId: UUID? = nil, year: Int? = nil) -> Endpoint {
        let suffix = statementQuery(periodId: periodId, year: year)
        return Endpoint(method: "GET", path: "/statements/income\(suffix)")
    }

    static func cashflowStatement(periodId: UUID? = nil, year: Int? = nil) -> Endpoint {
        let suffix = statementQuery(periodId: periodId, year: year)
        return Endpoint(method: "GET", path: "/statements/cashflow\(suffix)")
    }

    static func registerDeviceToken(apnsToken: String, bundleId: String) -> Endpoint {
        struct Body: Encodable {
            let apns_token: String
            let bundle_id: String
        }
        let body = try? JSONEncoder.api().encode(Body(apns_token: apnsToken, bundle_id: bundleId))
        return Endpoint(method: "POST", path: "/device-tokens", body: body)
    }

    static func deleteDeviceToken(apnsToken: String) -> Endpoint {
        Endpoint(method: "DELETE", path: "/device-tokens/\(apnsToken)")
    }

    func urlRequest(baseURL: URL) -> URLRequest {
        let fullURL = URL(string: baseURL.absoluteString + path) ?? baseURL
        var req = URLRequest(url: fullURL)
        req.httpMethod = method
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        if let body = body {
            req.httpBody = body
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        return req
    }
}
