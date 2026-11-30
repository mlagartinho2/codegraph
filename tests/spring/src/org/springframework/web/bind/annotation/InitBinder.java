package org.springframework.web.bind.annotation;

public @interface InitBinder {
    String[] value() default {};
}
