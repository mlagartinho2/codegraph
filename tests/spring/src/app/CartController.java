package app;

import org.springframework.stereotype.Controller;
import org.springframework.web.bind.annotation.*;

// "cart" lives in the session: Spring puts it back in the model on every request.
@Controller
@SessionAttributes("cart")
public class CartController {
    @InitBinder("cart")
    public void initCart() {}   // only the session attribute creates this binder: heuristic

    @InitBinder("other")
    public void initOther() {}  // nothing creates it: no link

    @GetMapping("/cart")
    public String show() { return "cart"; }
}
