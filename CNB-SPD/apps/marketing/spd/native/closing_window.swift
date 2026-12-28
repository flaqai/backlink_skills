// macOS window management only. No web content, input synthesis or CDP writes.
import AppKit
import ApplicationServices
func stop(_ code:String)->Never {print(code);exit(2)}
func get(_ e:AXUIElement,_ name:String)->AnyObject?{
 var v:CFTypeRef?
 guard AXUIElementCopyAttributeValue(e,("AX"+name) as CFString,&v) == .success else{return nil}
 return v
}
let a=CommandLine.arguments
guard a.count==7,let id=Int32(a[1]),let app=NSRunningApplication(processIdentifier:id),
 app.executableURL?.lastPathComponent=="BitBrowser",AXIsProcessTrusted(),NSScreen.screens.count==1 else {stop("unavailable")}
let root=AXUIElementCreateApplication(id)
AXUIElementSetMessagingTimeout(root,0.9)
let box=a.suffix(4).compactMap{Double($0)}
func matches(_ e:AXUIElement)->Bool {
 guard box.count==4,let pos=get(e,"Position"),let dim=get(e,"Size") else{return false}
 var point=CGPoint.zero
 var size=CGSize.zero
 guard AXValueGetValue(pos as! AXValue,.cgPoint,&point), AXValueGetValue(dim as! AXValue,.cgSize,&size) else{return false}
 return zip(box,[point.x,point.y,size.width,size.height]).allSatisfy{abs($0-$1)<2}
}
func front()->Bool {NSWorkspace.shared.frontmostApplication?.processIdentifier==id}
func quiet()->Bool { [CGEventType.leftMouseDown,.keyDown,.scrollWheel].allSatisfy{CGEventSource.secondsSinceLastEventType(.combinedSessionState,eventType:$0)>1.4} }
// A full-screen window on another macOS Space may disappear from AXWindows.
// Use only the original process's exact, unique Window menu item and verify bounds
// again. Never choose the first instance of a browser with the same application ID.
func candidates()->[AXUIElement] {
 (get(root,"Windows") as? [AXUIElement] ?? []).filter{ matches($0) && get($0,"Subrole") as? String=="AXStandardWindow" && get($0,"Minimized") as? Bool==false }
}
if a[2]=="locate" {
 let expected=readLine() ?? ""
 guard expected.count>=4,quiet(),let bar=get(root,"MenuBar") else {stop("not_ready")}
 var items=[AXUIElement]()
 for node in get(bar as! AXUIElement,"Children") as? [AXUIElement] ?? [] {
  if !["Window","窗口","視窗"].contains(get(node,"Title") as? String ?? "") {continue}
  for menu in get(node,"Children") as? [AXUIElement] ?? [] {
   items += (get(menu,"Children") as? [AXUIElement] ?? []).filter{
    get($0,"Title") as? String==expected && get($0,"Enabled") as? Bool==true
   }
  }
 }
 guard items.count==1, let item=items.first else {stop("ambiguous_window")}
 _=app.activate(options:[])
 RunLoop.current.run(until:Date(timeIntervalSinceNow:0.4))
 guard front(),quiet(),AXUIElementPerformAction(item,kAXPressAction as CFString) == .success else{stop("not_front")}
 RunLoop.current.run(until:Date(timeIntervalSinceNow:1.3))
 let current=candidates()
 guard current.count==1,let matched=current.first,front(),get(matched,"Main") as? Bool==true else{stop("not_original")}
 print("located");exit(0)
}
let winsAX=candidates()
guard winsAX.count==1, let window=winsAX.first,let full=get(window,"FullScreen") as? Bool else{stop("ambiguous")}
// Operate only on browser chrome. Match one tab in the already bound window.
// Never traverse a web page or select a tab by ordinal alone.
func tabs(_ e:AXUIElement,_ depth:Int=0)->[AXUIElement] {
 if depth>9 || get(e,"Role") as? String=="AXWebArea" {return []}
 if get(e,"Subrole") as? String=="AXTabButton" {return [e]}
 return (get(e,"Children") as? [AXUIElement] ?? []).flatMap{tabs($0,depth+1)}
}
if ["select","cleanup","probe"].contains(a[2]) {
 let expected=readLine() ?? ""
 guard expected.count>=3 else {stop("no_title")}
 let group=tabs(window)
 let candidates=group.filter { tab in
  ["Title","Description"].contains{ (get(tab,$0) as? String ?? "").hasPrefix(expected) }
 }
 guard candidates.count==1,let tab=candidates.first else{stop("ambiguous_tab")}
 if a[2]=="probe" {print(get(tab,"Selected") as? Bool==true ? "selected":"background");exit(0)}
 guard quiet() else{stop("in_use")}
 if a[2]=="select"{
  if get(tab,"Selected") as? Bool != true {
    guard AXUIElementPerformAction(tab,kAXPressAction as CFString) == .success else{stop("select_failed")}
    RunLoop.current.run(until:Date(timeIntervalSinceNow:0.31))
  }
  guard get(tab,"Selected") as? Bool==true else{stop("not_selected")}
  print("selected");exit(0)
 }
 guard group.count>1,get(tab,"Selected") as? Bool==true else{stop("keep")}
 let close=(get(tab,"Children") as? [AXUIElement] ?? []).filter { el in
   get(el,"Role") as? String=="AXButton" && ["关闭","关闭标签页","Close","Close tab"].contains(get(el,"Description") as? String ?? "")
 }
 guard close.count==1,AXUIElementPerformAction(close[0],kAXPressAction as CFString) == .success else {stop("keep")}
 print("closed");exit(0)
}
if a[2]=="state" { print(full ? "fullscreen":"window");exit(0) }
if a[2]=="enter" || a[2]=="restore" {
 let enter=a[2]=="enter"
 guard quiet() else{stop("in_use")}
 if enter && !front(){
  _=app.activate(options:[])
  for _ in 0..<18 {
   RunLoop.current.run(until:Date(timeIntervalSinceNow:0.09))
   if front(){break}
  }
 }
 if enter && get(window,"Main") as? Bool != true {
  guard AXUIElementPerformAction(window,kAXRaiseAction as CFString) == .success else{stop("raise")}
  RunLoop.current.run(until:Date(timeIntervalSinceNow:0.28))
 }
 guard front() else{stop("not_front")}
 guard get(window,"Main") as? Bool==true else{stop("not_main")}
 guard quiet() else{stop("in_use")}
 if enter != full {
  guard AXUIElementSetAttributeValue(window,"AXFullScreen" as CFString,enter ? kCFBooleanTrue : kCFBooleanFalse) == .success else {stop("failed")}
  RunLoop.current.run(until:Date(timeIntervalSinceNow:1.2))
 }
 if get(window,"FullScreen") as? Bool != enter {stop("transition")}
 if !enter {print("restored");exit(0)}
}
guard front(),get(window,"FullScreen") as? Bool==true else{stop("not_fullscreen")}
let bounds=CGDisplayBounds(CGMainDisplayID())
var gaps=[bounds.insetBy(dx:1,dy:1)]
let wins=CGWindowListCopyWindowInfo([.optionOnScreenOnly,.excludeDesktopElements],kCGNullWindowID) as? [[String:Any]] ?? []
for w in wins {
 guard let pid=w[kCGWindowOwnerPID as String] as? Int32,let layer=w[kCGWindowLayer as String] as? Int,layer>=0,let b=w[kCGWindowBounds as String] as? NSDictionary,let r=CGRect(dictionaryRepresentation:b),r.width>=2,r.height>=2,(w[kCGWindowAlpha as String] as? CGFloat ?? 1)>0.05 else {continue}
 if layer==CGWindowLevelForKey(.cursorWindow) && r.width<=48 && r.height<=64 { continue }
 if NSRunningApplication(processIdentifier:pid)?.bundleIdentifier=="com.openai.sky.dive"{continue}
 if !gaps.contains(where:{$0.intersects(r)}) {continue}
 guard pid==id else{exit(1)}
 if layer != 0 { continue }
 var next=[CGRect]()
 for g in gaps {
  let h=g.intersection(r)
  if h.isNull || h.isEmpty {next.append(g);continue}
  next += [
   CGRect(x:g.minX,y:g.minY,width:g.width,height:h.minY-g.minY),
   CGRect(x:g.minX,y:h.maxY,width:g.width,height:g.maxY-h.maxY),
   CGRect(x:g.minX,y:h.minY,width:h.minX-g.minX,height:h.height),
   CGRect(x:h.maxX,y:h.minY,width:g.maxX-h.maxX,height:h.height)].filter{!$0.isEmpty}
 }
 gaps=next
 if gaps.isEmpty {print("clear");exit(0)}
}
exit(1)
