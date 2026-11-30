package app;

import java.util.Map;
import org.springframework.stereotype.Controller;
import org.springframework.web.bind.annotation.*;

// View-rendering controller: which @InitBinder methods apply to which endpoint.
@Controller
public class PageController {
    @ModelAttribute("form")
    public Item form() { return new Item(); }

    @InitBinder("form")
    public void initForm() {}   // only a model entry: heuristic everywhere

    @InitBinder("item")
    public void initItem() {}   // save binds it (resolved); show adds it through a helper (heuristic)

    @InitBinder("nobody")
    public void initNobody() {} // nothing creates it: linked only where a model name is unknown

    @GetMapping("/page")
    public String show(Map<String, Object> model) { fill(model); return "page"; }

    @RequestMapping(path = "/page/save")
    public String save(Item item) { return "redirect:/page"; }

    @GetMapping("/page/dyn")
    public String dyn(Map<String, Object> model) {
        String key = "k" + System.nanoTime();
        model.put(key, new Item()); // name unknown statically
        return "page";
    }

    void fill(Map<String, Object> model) { model.put("item", new Item()); }
}
