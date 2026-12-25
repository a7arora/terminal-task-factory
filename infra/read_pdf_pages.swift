import Foundation
import PDFKit

let arguments = CommandLine.arguments
guard arguments.count == 4 else {
    fputs("usage: read_pdf_pages.swift PDF_PATH PAGE_START PAGE_END\n", stderr)
    exit(2)
}

let path = arguments[1]
guard let start = Int(arguments[2]), let end = Int(arguments[3]), start >= 1, end >= start else {
    fputs("page range must be 1-based and ordered\n", stderr)
    exit(2)
}
guard let document = PDFDocument(url: URL(fileURLWithPath: path)) else {
    fputs("could not open PDF\n", stderr)
    exit(2)
}
guard end <= document.pageCount else {
    fputs("requested page is outside the PDF\n", stderr)
    exit(2)
}

func readableText(_ page: PDFPage) -> String {
    guard let source = page.string else { return "" }
    let sourceChars = source as NSString
    var result = ""
    var previousChar = ""
    var previousBounds = CGRect.zero
    for index in 0..<sourceChars.length {
        let currentChar = sourceChars.substring(with: NSRange(location: index, length: 1))
        let currentBounds = page.characterBounds(at: index)
        if !result.isEmpty,
           !previousChar.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
           !currentChar.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            let sameLine = abs(previousBounds.midY - currentBounds.midY) < max(previousBounds.height, currentBounds.height) * 0.4
            let gap = currentBounds.minX - previousBounds.maxX
            if sameLine && gap > max(1.2, min(previousBounds.height, currentBounds.height) * 0.15) {
                result.append(" ")
            }
        }
        result += currentChar
        previousChar = currentChar
        previousBounds = currentBounds
    }
    return result
}

let pages = (start...end).map { number -> [String: Any] in
    let text = document.page(at: number - 1).map(readableText) ?? ""
    return ["page": number, "text": text]
}
let result: [String: Any] = ["page_count": document.pageCount, "pages": pages]
let data = try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
FileHandle.standardOutput.write(data)
