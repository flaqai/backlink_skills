"""Small Playwright helpers for one already identified form step."""

from playwright.sync_api import Error


def fill_text(locator, value: str, *, optional: bool = False) -> str:
    """Fill one visible, editable text field and verify its displayed value."""
    unavailable = "skipped optional" if optional else "needs inspection"
    try:
        if locator.count() != 1 or not locator.is_visible():
            return unavailable
        if locator.evaluate("(field) => Boolean(field.closest('[aria-hidden=true], [inert]'))"):
            return unavailable
        if not locator.is_editable(timeout=1500):
            return unavailable
        locator.fill(value, timeout=2000)
        return "filled" if locator.input_value(timeout=1500) == value else "needs inspection"
    except Error:
        return "needs inspection"


def select_free_option(option, label) -> bool:
    """Select a caller-verified free radio via its matching visible native label."""
    try:
        if option.count() != 1 or label.count() != 1 or not label.is_visible():
            return False
        option_id = option.get_attribute("id", timeout=1500)
        if not option_id or label.evaluate(
            "(label, expected) => label.control?.id === expected && label.control?.type === 'radio'",
            option_id, timeout=1500,
        ) is not True:
            return False
        if not option.is_enabled(timeout=1500):
            return False
        if not option.is_checked(timeout=1500):
            label.click(timeout=2000)
        return option.is_checked(timeout=1500)
    except Error:
        return False


def invalid_fields(form) -> list[dict[str, str]]:
    """Read the failing controls and their messages without submitting the form."""
    return form.evaluate("""form => Array.from(form.elements)
        .filter(field => (field.willValidate && !field.validity.valid) ||
                         field.getAttribute('aria-invalid') === 'true')
        .map(field => ({
            field: field.id || field.name || field.labels?.[0]?.textContent.trim() || '',
            message: field.validationMessage ||
                document.getElementById(field.getAttribute('aria-errormessage'))?.textContent.trim() || ''
        }))""", timeout=2000)


def category_actions(selector, option):
    """A product category dropdown only. No submit keys, coordinate guesses or force."""
    if not isinstance(option,str) or not option.strip() or len(option)>100:
        raise ValueError('请选择表内的实际分类')
    def read(page):
        el=page.locator(selector)
        if el.count()!=1:return None
        return el.evaluate("""(e,label)=>{
            if(e.tagName==='SELECT') {
                if(![...e.options].some(o=>!o.disabled&&o.text.trim()===label))return null;
                return e.selectedOptions[0]?.text.trim()===label;
            }
            if(e.getAttribute('role')!=='combobox'||!e.hasAttribute('aria-expanded'))return null;
            if(e.getAttribute('aria-busy')==='true')return null;
            if(e.matches('input,[contenteditable=true]'))return null;
            if(e.getAttribute('aria-expanded')!=='false')return false;
            if((e.innerText||'').trim()!==label)return false;
            if(e.hasAttribute('data-placeholder'))return false;
            const linked=e.getAttribute('aria-controls'),menu=linked&&document.getElementById(linked);
            const selected=menu?.querySelector('[role=option][aria-selected=true]');
            if(selected&&selected.innerText.trim()!==label)return false;
            return true;
        }""",option,timeout=1200)
    def choose(page,el,keyboard):
        if el.evaluate("e=>e.tagName==='SELECT'"):
            if keyboard:return
            el.select_option(label=option,timeout=1800)
            return
        if el.get_attribute('aria-expanded')!='true':
            if keyboard:
                el.focus(timeout=1200)
                el.press('ArrowDown',timeout=1200)
            else:el.click(timeout=1800)
        if el.get_attribute('aria-expanded')!='true':
            page.wait_for_timeout(300)
        if el.get_attribute('aria-expanded')!='true':return
        item=page.get_by_role('option',name=option,exact=True)
        if not item.count():page.wait_for_timeout(450)
        if item.count()!=1 or not item.is_enabled(timeout=900):
            raise ValueError('选项未加载或没有唯一匹配项，请核对实际分类')
        if keyboard:
            item.scroll_into_view_if_needed(timeout=1200)
            item.focus(timeout=900)
            if item.evaluate("e=>document.activeElement===e"):
                item.press("Space",timeout=1400)
                return
        item.click(timeout=1400)
    return (lambda page,el:choose(page,el,False),lambda page,el:choose(page,el,True),read)
