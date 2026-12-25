import AppKit
import CoreLocation
import Foundation
import ImageIO
import Photos

// MARK: - Data Models

struct LocationPayload: Codable {
    let lat: Double
    let lon: Double
    let altitude: Double?
    let horizontal_accuracy: Double?
}

struct ExifPayload: Codable {
    let make: String?
    let model: String?
    let software: String?
    let lens_model: String?
    let date_time_original: String?
    let offset_time_original: String?
    let exif_has_gps: Bool
}

struct ScannedAsset: Codable {
    let id: String
    let creation_date: String?
    let media_type: String
    let is_screenshot: Bool
    let is_live_photo: Bool
    let can_edit_properties: Bool
    let pixel_width: Int
    let pixel_height: Int
    let duration: Double
    let filename: String?
    let uti: String?
    let location: LocationPayload?
    let exif: ExifPayload?
    let exif_source: String
}

struct ScanResponse: Codable {
    let status: String
    let start_utc: String
    let end_utc: String
    let count: Int
    let assets: [ScannedAsset]
}

struct ApplyPlanItem: Codable {
    let id: String
    let lat: Double
    let lon: Double
    let altitude: Double?
    let filename: String?
    let source: String?
    let confidence: String?
}

struct ApplyPlanFile: Codable {
    let items: [ApplyPlanItem]
}

struct AppliedRecord: Codable {
    let id: String
    let filename: String?
    let applied_lat: Double
    let applied_lon: Double
    let applied_altitude: Double?
    let source: String?
    let confidence: String?
    let previous_location_was_nil: Bool
}

struct SkippedRecord: Codable {
    let id: String
    let reason: String
}

struct BatchAuditFile: Codable {
    let batch_id: String
    let created_at_utc: String
    let dry_run: Bool
    let applied_count: Int
    let skipped_count: Int
    let error: String?
    let applied: [AppliedRecord]
    let skipped: [SkippedRecord]
}

struct RollbackResponse: Codable {
    let status: String
    let batch_id: String
    let dry_run: Bool
    let reverted_count: Int
    let skipped_count: Int
    let reverted: [String]
    let skipped: [SkippedRecord]
    let error: String?
}

// MARK: - Helpers

func makeISOFormatter() -> ISO8601DateFormatter {
    let f = ISO8601DateFormatter()
    f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    f.timeZone = TimeZone(secondsFromGMT: 0)
    return f
}

func parseISO(_ str: String) -> Date? {
    let f1 = ISO8601DateFormatter()
    f1.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    if let d = f1.date(from: str) { return d }
    let f2 = ISO8601DateFormatter()
    f2.formatOptions = [.withInternetDateTime]
    return f2.date(from: str)
}

func authStatusString(_ s: PHAuthorizationStatus) -> String {
    switch s {
    case .notDetermined: return "notDetermined"
    case .restricted: return "restricted"
    case .denied: return "denied"
    case .authorized: return "authorized"
    case .limited: return "limited"
    @unknown default: return "unknown(\(s.rawValue))"
    }
}

func printJSON<T: Encodable>(_ value: T) {
    let enc = JSONEncoder()
    enc.outputFormatting = [.prettyPrinted, .sortedKeys]
    if let data = try? enc.encode(value), let str = String(data: data, encoding: .utf8) {
        print(str)
    }
}

func failJSON(_ message: String, code: Int32 = 1) -> Never {
    let payload: [String: String] = ["status": "error", "error": message]
    printJSON(payload)
    exit(code)
}

func requestAuthIfNeeded(prompt: Bool) -> PHAuthorizationStatus {
    let current = PHPhotoLibrary.authorizationStatus(for: .readWrite)
    if current != .notDetermined || !prompt {
        return current
    }
    var result = current
    let sema = DispatchSemaphore(value: 0)
    // Ensure AppKit is initialized so macOS can show the TCC dialog cleanly
    DispatchQueue.main.async {
        _ = NSApplication.shared
        NSApp.setActivationPolicy(.accessory)
        PHPhotoLibrary.requestAuthorization(for: .readWrite) { status in
            result = status
            sema.signal()
            DispatchQueue.main.async {
                NSApp.stop(nil)
            }
        }
    }
    DispatchQueue.global().async {
        _ = sema.wait(timeout: .now() + 120)
        DispatchQueue.main.async {
            NSApp.stop(nil)
        }
    }
    NSApplication.shared.run()
    return result
}

func extractExifLocalOnly(for asset: PHAsset) -> (ExifPayload?, String) {
    guard asset.mediaType == .image else {
        return (nil, "video_skipped")
    }
    var foundExif: ExifPayload? = nil
    var sourceLabel = "unavailable_cloud_only"

    autoreleasepool {
        let opts = PHImageRequestOptions()
        opts.isSynchronous = true
        opts.isNetworkAccessAllowed = false // HARD INVARIANT: never trigger iCloud RAW downloads
        opts.version = .original
        opts.deliveryMode = .fastFormat

        PHImageManager.default().requestImageDataAndOrientation(for: asset, options: opts) { data, _, _, info in
            guard let imgData = data else {
                if let inCloud = info?[PHImageResultIsInCloudKey] as? Bool, inCloud {
                    sourceLabel = "cloud_only"
                } else {
                    sourceLabel = "no_local_data"
                }
                return
            }
            guard let src = CGImageSourceCreateWithData(imgData as CFData, nil),
                  let props = CGImageSourceCopyPropertiesAtIndex(src, 0, nil) as? [String: Any]
            else {
                sourceLabel = "unreadable_exif"
                return
            }
            let tiff = props[kCGImagePropertyTIFFDictionary as String] as? [String: Any]
            let exif = props[kCGImagePropertyExifDictionary as String] as? [String: Any]
            let gps = props[kCGImagePropertyGPSDictionary as String] as? [String: Any]

            let make = (tiff?[kCGImagePropertyTIFFMake as String] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let model = (tiff?[kCGImagePropertyTIFFModel as String] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let software = (tiff?[kCGImagePropertyTIFFSoftware as String] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let lens = (exif?[kCGImagePropertyExifLensModel as String] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let dto = exif?[kCGImagePropertyExifDateTimeOriginal as String] as? String
            let offset = exif?["OffsetTimeOriginal"] as? String
            let hasGPS = (gps?[kCGImagePropertyGPSLatitude as String] != nil) && (gps?[kCGImagePropertyGPSLongitude as String] != nil)

            foundExif = ExifPayload(
                make: make,
                model: model,
                software: software,
                lens_model: lens,
                date_time_original: dto,
                offset_time_original: offset,
                exif_has_gps: hasGPS
            )
            sourceLabel = "local_original"
        }
    }
    return (foundExif, sourceLabel)
}

func primaryResourceInfo(for asset: PHAsset) -> (String?, String?) {
    let resources = PHAssetResource.assetResources(for: asset)
    let preferredTypes: [PHAssetResourceType] = [.photo, .video, .fullSizePhoto, .alternatePhoto]
    let chosen = preferredTypes.compactMap { t in resources.first(where: { $0.type == t }) }.first ?? resources.first
    return (chosen?.originalFilename, chosen?.uniformTypeIdentifier)
}

// MARK: - Commands

func cmdAuth(args: [String]) {
    let shouldPrompt = args.contains("--prompt")
    let status = requestAuthIfNeeded(prompt: shouldPrompt)
    let payload: [String: String] = [
        "status": "ok",
        "authorization": authStatusString(status),
        "authorized": (status == .authorized || status == .limited) ? "true" : "false",
    ]
    printJSON(payload)
}

func cmdScan(args: [String]) {
    let status = PHPhotoLibrary.authorizationStatus(for: .readWrite)
    guard status == .authorized || status == .limited else {
        failJSON("Photos authorization required (current status: \(authStatusString(status))). Run 'GeoBridge auth --prompt' or open GeoBridge.app first.", code: 2)
    }

    var days = 5.0
    var startDate: Date? = nil
    var endDate = Date()
    var skipExif = false
    var includeAllBursts = false

    var i = 0
    while i < args.count {
        switch args[i] {
        case "--days":
            if i + 1 < args.count, let d = Double(args[i + 1]) { days = d; i += 1 }
        case "--start":
            if i + 1 < args.count { startDate = parseISO(args[i + 1]); i += 1 }
        case "--end":
            if i + 1 < args.count, let d = parseISO(args[i + 1]) { endDate = d; i += 1 }
        case "--skip-exif":
            skipExif = true
        case "--include-all-bursts":
            includeAllBursts = true
        default:
            break
        }
        i += 1
    }

    let effectiveStart = startDate ?? endDate.addingTimeInterval(-days * 86400.0)
    let fetchOpts = PHFetchOptions()
    fetchOpts.predicate = NSPredicate(
        format: "creationDate >= %@ AND creationDate <= %@",
        effectiveStart as NSDate,
        endDate as NSDate
    )
    fetchOpts.sortDescriptors = [NSSortDescriptor(key: "creationDate", ascending: true)]
    fetchOpts.includeAllBurstAssets = includeAllBursts

    let result = PHAsset.fetchAssets(with: fetchOpts)
    let iso = makeISOFormatter()
    var items: [ScannedAsset] = []
    items.reserveCapacity(result.count)

    for idx in 0..<result.count {
        let a = result.object(at: idx)
        let (fname, uti) = primaryResourceInfo(for: a)
        let locPayload: LocationPayload?
        if let loc = a.location {
            locPayload = LocationPayload(
                lat: loc.coordinate.latitude,
                lon: loc.coordinate.longitude,
                altitude: loc.verticalAccuracy >= 0 ? loc.altitude : nil,
                horizontal_accuracy: loc.horizontalAccuracy >= 0 ? loc.horizontalAccuracy : nil
            )
        } else {
            locPayload = nil
        }

        let (exifPayload, exifSource): (ExifPayload?, String)
        if skipExif {
            (exifPayload, exifSource) = (nil, "skipped")
        } else {
            (exifPayload, exifSource) = extractExifLocalOnly(for: a)
        }

        let mediaStr: String
        switch a.mediaType {
        case .image: mediaStr = "image"
        case .video: mediaStr = "video"
        default: mediaStr = "other"
        }

        items.append(
            ScannedAsset(
                id: a.localIdentifier,
                creation_date: a.creationDate.map { iso.string(from: $0) },
                media_type: mediaStr,
                is_screenshot: a.mediaSubtypes.contains(.photoScreenshot),
                is_live_photo: a.mediaSubtypes.contains(.photoLive),
                can_edit_properties: a.canPerform(.properties),
                pixel_width: a.pixelWidth,
                pixel_height: a.pixelHeight,
                duration: a.duration,
                filename: fname,
                uti: uti,
                location: locPayload,
                exif: exifPayload,
                exif_source: exifSource
            )
        )
    }

    let resp = ScanResponse(
        status: "ok",
        start_utc: iso.string(from: effectiveStart),
        end_utc: iso.string(from: endDate),
        count: items.count,
        assets: items
    )
    printJSON(resp)
}

func cmdThumb(args: [String]) {
    let status = PHPhotoLibrary.authorizationStatus(for: .readWrite)
    guard status == .authorized || status == .limited else {
        failJSON("Photos authorization required", code: 2)
    }

    var assetID: String? = nil
    var outPath: String? = nil
    var size = 360.0
    var allowNetwork = false

    var i = 0
    while i < args.count {
        switch args[i] {
        case "--id": if i + 1 < args.count { assetID = args[i + 1]; i += 1 }
        case "--out": if i + 1 < args.count { outPath = args[i + 1]; i += 1 }
        case "--size": if i + 1 < args.count, let s = Double(args[i + 1]) { size = s; i += 1 }
        case "--allow-network": allowNetwork = true
        default: break
        }
        i += 1
    }

    guard let id = assetID, let out = outPath else {
        failJSON("Usage: GeoBridge thumb --id <localIdentifier> --out <path> [--size 360]")
    }

    let fetched = PHAsset.fetchAssets(withLocalIdentifiers: [id], options: nil)
    guard let asset = fetched.firstObject else {
        failJSON("Asset not found: \(id)")
    }

    let opts = PHImageRequestOptions()
    opts.isSynchronous = true
    opts.isNetworkAccessAllowed = allowNetwork
    opts.deliveryMode = .highQualityFormat
    opts.resizeMode = .fast

    var wrote = false
    PHImageManager.default().requestImage(
        for: asset,
        targetSize: CGSize(width: size, height: size),
        contentMode: .aspectFit,
        options: opts
    ) { image, _ in
        guard let nsImage = image,
              let tiffData = nsImage.tiffRepresentation,
              let bitmap = NSBitmapImageRep(data: tiffData),
              let jpegData = bitmap.representation(using: .jpeg, properties: [.compressionFactor: 0.78])
        else { return }
        do {
            try jpegData.write(to: URL(fileURLWithPath: out))
            wrote = true
        } catch {}
    }

    if !wrote {
        failJSON("Could not render thumbnail for \(id)")
    }
    printJSON(["status": "ok", "out": out])
}

func cmdApply(args: [String]) {
    let status = PHPhotoLibrary.authorizationStatus(for: .readWrite)
    guard status == .authorized || status == .limited else {
        failJSON("Photos authorization required", code: 2)
    }

    var planPath: String? = nil
    var rollbackDir = "."
    var batchSize = 25
    var dryRun = false

    var i = 0
    while i < args.count {
        switch args[i] {
        case "--plan": if i + 1 < args.count { planPath = args[i + 1]; i += 1 }
        case "--rollback-dir": if i + 1 < args.count { rollbackDir = args[i + 1]; i += 1 }
        case "--batch-size": if i + 1 < args.count, let b = Int(args[i + 1]) { batchSize = max(1, min(50, b)); i += 1 }
        case "--dry-run": dryRun = true
        default: break
        }
        i += 1
    }

    guard let path = planPath else {
        failJSON("Usage: GeoBridge apply --plan <plan.json> --rollback-dir <dir> [--batch-size 25] [--dry-run]")
    }

    let planData: Data
    let plan: ApplyPlanFile
    do {
        planData = try Data(contentsOf: URL(fileURLWithPath: path))
        plan = try JSONDecoder().decode(ApplyPlanFile.self, from: planData)
    } catch {
        failJSON("Failed to decode plan file: \(error.localizedDescription)")
    }

    let iso = makeISOFormatter()
    let nowStr = iso.string(from: Date())
    let batchID = "batch_" + nowStr.replacingOccurrences(of: ":", with: "").replacingOccurrences(of: ".", with: "")

    var applied: [AppliedRecord] = []
    var skipped: [SkippedRecord] = []
    var fatalError: String? = nil

    // Chunked commits to keep photolibraryd / cloudphotod calm
    for chunkStart in stride(from: 0, to: plan.items.count, by: batchSize) {
        let chunk = Array(plan.items[chunkStart..<min(chunkStart + batchSize, plan.items.count)])
        let ids = chunk.map { $0.id }
        let fetched = PHAsset.fetchAssets(withLocalIdentifiers: ids, options: nil)
        var assetByID: [String: PHAsset] = [:]
        for k in 0..<fetched.count {
            let a = fetched.object(at: k)
            assetByID[a.localIdentifier] = a
        }

        var validPairs: [(PHAsset, ApplyPlanItem)] = []
        for item in chunk {
            guard (-90.0...90.0).contains(item.lat),
                  (-180.0...180.0).contains(item.lon),
                  !(item.lat == 0.0 && item.lon == 0.0)
            else {
                skipped.append(SkippedRecord(id: item.id, reason: "invalid_coordinates"))
                continue
            }
            guard let asset = assetByID[item.id] else {
                skipped.append(SkippedRecord(id: item.id, reason: "asset_not_found"))
                continue
            }
            // HARD INVARIANT #1: NEVER overwrite existing GPS
            if asset.location != nil {
                skipped.append(SkippedRecord(id: item.id, reason: "already_has_location"))
                continue
            }
            // HARD INVARIANT #2: Must be mutable
            if !asset.canPerform(.properties) {
                skipped.append(SkippedRecord(id: item.id, reason: "not_editable"))
                continue
            }
            // HARD INVARIANT #3: Never tag screenshots
            if asset.mediaSubtypes.contains(.photoScreenshot) {
                skipped.append(SkippedRecord(id: item.id, reason: "screenshot_excluded"))
                continue
            }
            validPairs.append((asset, item))
        }

        if validPairs.isEmpty { continue }

        if dryRun {
            for (asset, item) in validPairs {
                let (fname, _) = primaryResourceInfo(for: asset)
                applied.append(
                    AppliedRecord(
                        id: item.id,
                        filename: item.filename ?? fname,
                        applied_lat: item.lat,
                        applied_lon: item.lon,
                        applied_altitude: item.altitude,
                        source: item.source,
                        confidence: item.confidence,
                        previous_location_was_nil: true
                    )
                )
            }
            continue
        }

        do {
            try PHPhotoLibrary.shared().performChangesAndWait {
                for (asset, item) in validPairs {
                    let req = PHAssetChangeRequest(for: asset)
                    let coord = CLLocationCoordinate2D(latitude: item.lat, longitude: item.lon)
                    let ts = asset.creationDate ?? Date()
                    if let alt = item.altitude {
                        req.location = CLLocation(
                            coordinate: coord,
                            altitude: alt,
                            horizontalAccuracy: 10.0,
                            verticalAccuracy: 10.0,
                            timestamp: ts
                        )
                    } else {
                        req.location = CLLocation(
                            coordinate: coord,
                            altitude: 0.0,
                            horizontalAccuracy: 10.0,
                            verticalAccuracy: -1.0,
                            timestamp: ts
                        )
                    }
                }
            }
            for (asset, item) in validPairs {
                let (fname, _) = primaryResourceInfo(for: asset)
                applied.append(
                    AppliedRecord(
                        id: item.id,
                        filename: item.filename ?? fname,
                        applied_lat: item.lat,
                        applied_lon: item.lon,
                        applied_altitude: item.altitude,
                        source: item.source,
                        confidence: item.confidence,
                        previous_location_was_nil: true
                    )
                )
            }
            // Gentle pacing between chunks for iCloud Photos
            if chunkStart + batchSize < plan.items.count {
                Thread.sleep(forTimeInterval: 0.35)
            }
        } catch {
            fatalError = "Halted on chunk starting at \(chunkStart): \(error.localizedDescription)"
            break
        }
    }

    let audit = BatchAuditFile(
        batch_id: batchID,
        created_at_utc: nowStr,
        dry_run: dryRun,
        applied_count: applied.count,
        skipped_count: skipped.count,
        error: fatalError,
        applied: applied,
        skipped: skipped
    )

    if !dryRun && !applied.isEmpty {
        let fm = FileManager.default
        let dirURL = URL(fileURLWithPath: rollbackDir)
        try? fm.createDirectory(at: dirURL, withIntermediateDirectories: true)
        let auditURL = dirURL.appendingPathComponent("\(batchID).json")
        let enc = JSONEncoder()
        enc.outputFormatting = [.prettyPrinted, .sortedKeys]
        if let bytes = try? enc.encode(audit) {
            try? bytes.write(to: auditURL)
        }
    }

    printJSON(audit)
    if fatalError != nil { exit(1) }
}

func cmdRollback(args: [String]) {
    let status = PHPhotoLibrary.authorizationStatus(for: .readWrite)
    guard status == .authorized || status == .limited else {
        failJSON("Photos authorization required", code: 2)
    }

    var batchPath: String? = nil
    var batchSize = 25
    var dryRun = false

    var i = 0
    while i < args.count {
        switch args[i] {
        case "--batch": if i + 1 < args.count { batchPath = args[i + 1]; i += 1 }
        case "--batch-size": if i + 1 < args.count, let b = Int(args[i + 1]) { batchSize = max(1, min(50, b)); i += 1 }
        case "--dry-run": dryRun = true
        default: break
        }
        i += 1
    }

    guard let path = batchPath else {
        failJSON("Usage: GeoBridge rollback --batch <batch.json> [--dry-run]")
    }

    let audit: BatchAuditFile
    do {
        let data = try Data(contentsOf: URL(fileURLWithPath: path))
        audit = try JSONDecoder().decode(BatchAuditFile.self, from: data)
    } catch {
        failJSON("Failed to read rollback batch file: \(error.localizedDescription)")
    }

    var reverted: [String] = []
    var skipped: [SkippedRecord] = []
    var fatalError: String? = nil

    for chunkStart in stride(from: 0, to: audit.applied.count, by: batchSize) {
        let chunk = Array(audit.applied[chunkStart..<min(chunkStart + batchSize, audit.applied.count)])
        let ids = chunk.map { $0.id }
        let fetched = PHAsset.fetchAssets(withLocalIdentifiers: ids, options: nil)
        var assetByID: [String: PHAsset] = [:]
        for k in 0..<fetched.count {
            let a = fetched.object(at: k)
            assetByID[a.localIdentifier] = a
        }

        var toRevert: [PHAsset] = []
        for rec in chunk {
            guard let asset = assetByID[rec.id] else {
                skipped.append(SkippedRecord(id: rec.id, reason: "asset_not_found"))
                continue
            }
            guard let curLoc = asset.location else {
                skipped.append(SkippedRecord(id: rec.id, reason: "already_nil"))
                continue
            }
            // Safety check: only clear if location still matches what we wrote (~50m tolerance)
            let expected = CLLocation(latitude: rec.applied_lat, longitude: rec.applied_lon)
            if curLoc.distance(from: expected) > 50.0 {
                skipped.append(SkippedRecord(id: rec.id, reason: "modified_externally"))
                continue
            }
            toRevert.append(asset)
        }

        if toRevert.isEmpty { continue }

        if dryRun {
            reverted.append(contentsOf: toRevert.map { $0.localIdentifier })
            continue
        }

        do {
            try PHPhotoLibrary.shared().performChangesAndWait {
                for asset in toRevert {
                    let req = PHAssetChangeRequest(for: asset)
                    req.location = nil
                }
            }
            reverted.append(contentsOf: toRevert.map { $0.localIdentifier })
            if chunkStart + batchSize < audit.applied.count {
                Thread.sleep(forTimeInterval: 0.35)
            }
        } catch {
            fatalError = "Rollback halted on chunk \(chunkStart): \(error.localizedDescription)"
            break
        }
    }

    let resp = RollbackResponse(
        status: fatalError == nil ? "ok" : "error",
        batch_id: audit.batch_id,
        dry_run: dryRun,
        reverted_count: reverted.count,
        skipped_count: skipped.count,
        reverted: reverted,
        skipped: skipped,
        error: fatalError
    )
    printJSON(resp)
    if fatalError != nil { exit(1) }
}

// MARK: - Main Entrypoint

let rawArgs = Array(CommandLine.arguments.dropFirst())
let filteredArgs = rawArgs.filter { !$0.hasPrefix("-psn_") }

if filteredArgs.isEmpty {
    // Launched via Finder / `open GeoBridge.app` — trigger Photos authorization prompt cleanly
    cmdAuth(args: ["--prompt"])
} else {
    let cmd = filteredArgs[0]
    let rest = Array(filteredArgs.dropFirst())
    switch cmd {
    case "auth": cmdAuth(args: rest)
    case "scan": cmdScan(args: rest)
    case "thumb": cmdThumb(args: rest)
    case "apply": cmdApply(args: rest)
    case "rollback": cmdRollback(args: rest)
    default:
        failJSON("Unknown command '\(cmd)'. Supported: auth, scan, thumb, apply, rollback")
    }
}
