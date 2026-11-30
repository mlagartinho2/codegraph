package org.springframework.web.bind.annotation;

@RequestMapping(method = RequestMethod.GET)
public @interface GetMapping {
    String[] value() default {};
    String[] path() default {};
}
