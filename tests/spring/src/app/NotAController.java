package app;

import org.springframework.web.bind.annotation.GetMapping;

public class NotAController {
    @GetMapping("/ignored")
    public void ignored() {}
}
