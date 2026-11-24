import AppKit

/// Keep existing native menu items (and their keyboard selection) as values change.
@MainActor
struct MenuUpdate {
    let menu: NSMenu
    let target: AnyObject
    private var ordered: [NSMenuItem] = []

    init(_ menu: NSMenu, target: AnyObject) {
        self.menu = menu
        self.target = target
    }

    private mutating func item(_ key: String, make: () -> NSMenuItem) -> NSMenuItem {
        let id = NSUserInterfaceItemIdentifier(key)
        let item = menu.items.first { $0.identifier == id } ?? make()
        item.identifier = id
        ordered.append(item)
        return item
    }

    @discardableResult
    mutating func row(_ key: String, _ title: String, action: Selector? = nil, enabled: Bool = true) -> NSMenuItem {
        let row = item(key) { NSMenuItem() }
        row.title = title
        row.target = target
        row.action = action
        row.isEnabled = enabled && action != nil
        return row
    }

    mutating func heading(_ key: String, _ title: String) {
        item(key) { NSMenuItem.sectionHeader(title: title) }.title = title
    }

    mutating func separator(_ key: String) {
        _ = item(key) { NSMenuItem.separator() }
    }

    func apply() {
        for item in menu.items where !ordered.contains(item) { menu.removeItem(item) }
        for (index, item) in ordered.enumerated() where menu.index(of: item) != index {
            if item.menu === menu { menu.removeItem(item) }
            menu.insertItem(item, at: index)
        }
    }
}
