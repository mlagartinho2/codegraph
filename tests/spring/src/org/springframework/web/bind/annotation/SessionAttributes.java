package org.springframework.web.bind.annotation;

public @interface SessionAttributes {
    String[] value() default {};
    String[] names() default {};
    Class<?>[] types() default {};
}
