import XCTest

final class EndpointTests: XCTestCase {
    private let base = URL(string: "https://example.com/api")!

    func testPathsSitUnderTheAPIPrefix() {
        XCTAssertEqual(Endpoint.periods.urlRequest(baseURL: base).url?.absoluteString,
                       "https://example.com/api/periods")
        XCTAssertEqual(Endpoint.dashboard(year: 2026).urlRequest(baseURL: base).url?.absoluteString,
                       "https://example.com/api/dashboard?year=2026")
    }

    func testDeviceTokensMovedOutOfAuth() {
        let register = Endpoint.registerDeviceToken(apnsToken: "abc", bundleId: "b").urlRequest(baseURL: base)
        XCTAssertEqual(register.httpMethod, "POST")
        XCTAssertEqual(register.url?.absoluteString, "https://example.com/api/device-tokens")
        XCTAssertEqual(register.value(forHTTPHeaderField: "Content-Type"), "application/json")

        let delete = Endpoint.deleteDeviceToken(apnsToken: "abc").urlRequest(baseURL: base)
        XCTAssertEqual(delete.httpMethod, "DELETE")
        XCTAssertEqual(delete.url?.absoluteString, "https://example.com/api/device-tokens/abc")
    }
}
