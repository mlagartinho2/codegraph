package app;

import org.springframework.web.bind.annotation.*;

@RestController
public class ItemController implements ItemApi {
    static final String BASE = "/c";

    public String get(int id) { return ""; }

    @ModelAttribute("item")
    public Item load() { return new Item(); }

    public void notALoader(@ModelAttribute Item item) {}

    @InitBinder("item")
    public void initItemBinder() {}

    @RequestMapping(path = BASE + "/any")
    public void any() {}
}
