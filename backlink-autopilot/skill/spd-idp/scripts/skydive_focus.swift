// Focus only the existing, idle Skydive composer. No typing, clicks, clipboard or process restart.
import AppKit
import ApplicationServices

typealias Element = AXUIElement
func finish(_ code:String) -> Never { print(code); exit(0) }
func get(_ e:Element,_ key:String) -> AnyObject? {
    var result:CFTypeRef?
    guard AXUIElementCopyAttributeValue(e, ("AX"+key) as CFString, &result) == .success else {return nil}
    return result
}
func text(_ e:Element,_ key:String) -> String {get(e,key) as? String ?? ""}
func children(_ e:Element,_ k:String="Children") -> [Element] {get(e,k) as? [Element] ?? []}
func tree(_ e:Element,_ d:Int=0) -> [Element] {[e]+(d<9 ? children(e).flatMap{tree($0,d+1)}:[])}
let workspace=NSWorkspace.shared
let bundle="com.openai.sky.dive"
guard AXIsProcessTrusted() else {finish("permission_unavailable")}
let apps=NSRunningApplication.runningApplications(withBundleIdentifier:bundle)
guard apps.count==1, let client=apps.first, let url=client.bundleURL,
      let front=workspace.frontmostApplication else {finish("composer_not_ready")}
let pid=client.processIdentifier
let app=AXUIElementCreateApplication(pid)
AXUIElementSetMessagingTimeout(app,0.5)
func inspect() -> String {
    guard !client.isTerminated,let m=get(app,"MenuBar") else {return "composer_not_ready"}
    let items=children(m as! Element).filter{text($0,"Title")=="Session"}.flatMap{children($0)}.flatMap{children($0)}
    guard let stop=items.first(where:{text($0,"Title")=="Stop Skydive"}),
          get(stop,"Enabled") as? Bool == false else {return "busy"}
    let nodes=children(app,"Windows").flatMap{tree($0)}
    if nodes.contains(where:{ n in text(n,"Role")=="AXUnknown" && ["Title","Description","Value","Help","Identifier"].contains(where:{text(n,$0)=="Working"}) }) {return "busy"}
    let inputs=nodes.filter{text($0,"Role")=="AXTextArea"}
    if inputs.isEmpty && items.contains(where:{text($0,"Title")=="Show Composer"}) {return "hidden"}
    guard inputs.count==1, let x=inputs.first, text(x,"Description")=="Instructions",
          let value=get(x,"Value") as? String else {return "composer_not_ready"}
    guard value.isEmpty else {return "draft_preserved"}
    guard get(x,"Focused") as? Bool == true, let responder=get(app,"FocusedUIElement"),CFEqual(responder,x) else {return "unfocused"}
    return "ready"
}
func awaitReady() -> String {
    var status="unfocused"
    for _ in 0..<16 {
        RunLoop.current.run(until:Date(timeIntervalSinceNow:0.065))
        status=inspect()
        if status != "unfocused" && status != "hidden" {break}
    }
    return status
}
let initial=inspect()
if initial != "unfocused" {finish(initial)}
guard workspace.frontmostApplication?.processIdentifier==front.processIdentifier,
      inspect()=="unfocused" else {finish("composer_not_ready")}
let config=NSWorkspace.OpenConfiguration()
config.createsNewApplicationInstance=false
config.activates=true
let group=DispatchGroup()
group.enter()
final class Reply: @unchecked Sendable { var pid:pid_t? }
let reply=Reply()
workspace.openApplication(at:url,configuration:config) { instance,_ in
    reply.pid=instance?.processIdentifier
    group.leave()
}
let deadline=Date(timeIntervalSinceNow:2.0)
while group.wait(timeout:.now()) != .success && Date()<deadline {
    RunLoop.current.run(until:Date(timeIntervalSinceNow:0.035))
}
guard group.wait(timeout:.now()) == .success,reply.pid==pid,!client.isTerminated else {finish("composer_not_ready")}
var result=awaitReady()
if front.processIdentifier != pid {
    if workspace.frontmostApplication?.processIdentifier==pid {
        guard !front.isTerminated else {finish("foreground_changed")}
        _=front.activate(options:[])
        for _ in 0..<15 {
            if workspace.frontmostApplication?.processIdentifier==front.processIdentifier {break}
            RunLoop.current.run(until:Date(timeIntervalSinceNow:0.04))
        }
    }
    if workspace.frontmostApplication?.processIdentifier==pid && result=="ready" {finish("return_page")}
    guard workspace.frontmostApplication?.processIdentifier==front.processIdentifier else {finish("foreground_changed")}
    result=inspect()
}
finish(result=="ready" ? "restored" : (result=="unfocused" || result=="hidden" ? "composer_not_ready":result))
